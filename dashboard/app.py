#!/usr/bin/env python3
"""
IgrisPay Treasury Console.

Dark-slate console for managing Solana payroll streams, CoinGecko Pro
crash-protection telemetry, QA/Sentinel verification, and Employer, Worker,
and Admin views on Solana Devnet.
"""

import hashlib
import json
import os
import struct
import sys
import time
from pathlib import Path
from typing import Any, Dict

import streamlit as st
from dotenv import load_dotenv
from solana.rpc.api import Client
from solders.instruction import AccountMeta, Instruction
from solders.keypair import Keypair
from solders.message import Message
from solders.pubkey import Pubkey
from solders.system_program import ID as SYSTEM_PROGRAM_ID
from solders.transaction import Transaction

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR / "agent"))

from igris_sentinel import (  # noqa: E402
    DEFAULT_RPC_URL,
    anchor_discriminator,
    compute_stress_score,
    fetch_coingecko_telemetry,
    rpc_call_with_backoff,
)
from qa_sentinel import evaluate_deliverable, verify_authorship_and_timestamp  # noqa: E402
from spec_agent import decompose_job_spec  # noqa: E402

load_dotenv(ROOT_DIR / ".env")

DEVNET_PROGRAM_ID = "14USbwXUXPVBrmbUmXq1nmxJB1TW4VqeASdwromDuEZH"
LAMPORTS_PER_SOL = 1_000_000_000

st.set_page_config(
    page_title="IgrisPay | Treasury Console",
    layout="wide",
    initial_sidebar_state="collapsed",
)

st.markdown(
    """
<style>
@import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&family=JetBrains+Mono:wght@400;500;600&display=swap');

html, body, [class*="css"] {
    font-family: 'Inter', -apple-system, BlinkMacSystemFont, sans-serif;
    background-color: #0B0F19;
    color: #E5E7EB;
}
.stApp {
    background-color: #0B0F19;
}
code, pre, .mono {
    font-family: 'JetBrains Mono', monospace;
}
.igris-card {
    background-color: #111827;
    border: 1px solid #1F2937;
    border-radius: 8px;
    padding: 1.15rem 1.25rem;
    margin-bottom: 1rem;
}
.igris-label {
    font-size: 0.72rem;
    text-transform: uppercase;
    letter-spacing: 0.08em;
    color: #9CA3AF;
    margin-bottom: 0.25rem;
}
.igris-value {
    font-family: 'JetBrains Mono', monospace;
    font-size: 1.45rem;
    font-weight: 600;
    color: #F9FAFB;
}
.igris-sub {
    font-size: 0.78rem;
    color: #6B7280;
    margin-top: 0.25rem;
}
</style>
""",
    unsafe_allow_html=True,
)


def load_keypair_from_path(path_str: str) -> Keypair:
    with open(path_str, "r", encoding="utf-8") as f:
        return Keypair.from_bytes(bytes(json.load(f)))


def send_devnet_ix(rpc_url: str, signer_kp: Keypair, ix: Instruction) -> str:
    client = Client(rpc_url)
    bh = rpc_call_with_backoff(lambda: client.get_latest_blockhash()).value.blockhash
    msg = Message.new_with_blockhash([ix], signer_kp.pubkey(), bh)
    tx = Transaction([signer_kp], msg, bh)
    sig = rpc_call_with_backoff(lambda: client.send_transaction(tx)).value
    return str(sig)


# Header
st.markdown(
    """
    <div style="display:flex;justify-content:space-between;align-items:center;border-bottom:1px solid #1F2937;padding-bottom:0.85rem;margin-bottom:1.25rem;">
        <div>
            <div style="font-size:1.4rem;font-weight:700;color:#F9FAFB;letter-spacing:-0.02em;">IGRISPAY</div>
            <div style="font-size:0.82rem;color:#9CA3AF;">Milestone-Verified Payroll &amp; Crash-Protection Protocol | Solana Devnet</div>
        </div>
        <div style="text-align:right;font-family:'JetBrains Mono',monospace;font-size:0.75rem;color:#9CA3AF;">
            <div>PROGRAM: 14USbwXUXPVBrmbUmXq1nmxJB1TW4VqeASdwromDuEZH</div>
            <div>Data powered by CoinGecko API</div>
        </div>
    </div>
    """,
    unsafe_allow_html=True,
)

# Role Switcher & Saved Keypair Profile
if "notifications" not in st.session_state:
    st.session_state["notifications"] = []
if "active_section" not in st.session_state:
    st.session_state["active_section"] = "Employer Onboarding & Batch Payroll"

ROLE_OPTIONS = ["Employer", "Worker", "Admin"]
SECTIONS = [
    "Employer Onboarding & Batch Payroll",
    "Worker Deliverable & Payday Portal",
    "Sentinel & Risk Controls",
]
ROLE_ACTION_ACCESS = {
    "Employer": {"Employer Onboarding & Batch Payroll", "Sentinel & Risk Controls"},
    "Worker": {"Worker Deliverable & Payday Portal"},
    "Admin": set(SECTIONS),
}

role_col1, role_col2 = st.columns([1, 2])
with role_col1:
    active_role = st.selectbox(
        "Active Role",
        ROLE_OPTIONS,
        help="Switch between Employer, Worker, and Admin.",
    )
with role_col2:
    with st.expander("What is a Keypair JSON Path? (Wallet Setup Guide)", expanded=False):
        st.markdown(
            "A **Keypair JSON Path** is the local file path to your Solana wallet's secret key "
            "(for example, `~/.config/solana/id.json` or `./worker_wallet.json`). "
            "You can generate one with `solana-keygen new --outfile wallet.json`."
        )

# Telemetry Row
api_key = os.getenv("COINGECKO_PRO_API_KEY", "")
rpc_url = os.getenv("SOLANA_RPC_URL", DEFAULT_RPC_URL)
program_id = Pubkey.from_string(DEVNET_PROGRAM_ID)

if "telemetry" not in st.session_state:
    if api_key:
        try:
            st.session_state["telemetry"] = fetch_coingecko_telemetry(api_key)
        except Exception:
            st.session_state["telemetry"] = {
                "sol_price_usd": 142.50,
                "price_change_24h_pct": -2.4,
                "volume_24h_usd": 3_400_000_000.0,
                "dex_pool_liquidity_usd": 45_000_000.0,
                "dex_pool_price_change_1h_pct": -0.6,
                "source": "fallback",
            }
    else:
        st.session_state["telemetry"] = {
            "sol_price_usd": 142.50,
            "price_change_24h_pct": -2.4,
            "volume_24h_usd": 3_400_000_000.0,
            "dex_pool_liquidity_usd": 45_000_000.0,
            "dex_pool_price_change_1h_pct": -0.6,
            "source": "simulated-baseline",
        }

telemetry: Dict[str, Any] = st.session_state["telemetry"]
dd_bps, stress_score = compute_stress_score(telemetry)
raw_source = telemetry.get("source", "coingecko")
source_label = (
    "Live (CoinGecko Pro API)"
    if raw_source == "coingecko-pro-api"
    else "Simulated Baseline (No API Key)"
    if raw_source == "simulated-baseline"
    else "Fallback (Offline Estimate)"
)

c1, c2, c3, c4 = st.columns(4)
with c1:
    st.markdown(
        f'<div class="igris-card"><div class="igris-label">SOL Spot Price</div>'
        f'<div class="igris-value">${telemetry.get("sol_price_usd", 0.0):,.2f}</div>'
        f'<div class="igris-sub">Feed: {source_label}</div></div>',
        unsafe_allow_html=True,
    )
with c2:
    st.markdown(
        f'<div class="igris-card"><div class="igris-label">24h Market Drawdown</div>'
        f'<div class="igris-value">{telemetry.get("price_change_24h_pct", 0.0):+.2f}%</div>'
        f'<div class="igris-sub">{dd_bps / 100:.2f}% ({dd_bps} bps) observed</div></div>',
        unsafe_allow_html=True,
    )
with c3:
    st.markdown(
        f'<div class="igris-card"><div class="igris-label">Liquidity Stress Score</div>'
        f'<div class="igris-value">{stress_score} / 100</div>'
        f'<div class="igris-sub">Threshold-gated release</div></div>',
        unsafe_allow_html=True,
    )
with c4:
    st.markdown(
        '<div class="igris-card"><div class="igris-label">Dispute Window</div>'
        '<div class="igris-value">48 Hours</div>'
        '<div class="igris-sub">Optimistic auto-vesting (172,800s)</div></div>',
        unsafe_allow_html=True,
    )

st.markdown("### Self-Serve Operations Console")

# Unified Top Navigation Bar
nav_cols = st.columns(len(SECTIONS))
for idx, section_name in enumerate(SECTIONS):
    is_current = st.session_state["active_section"] == section_name
    if nav_cols[idx].button(
        section_name,
        key=f"nav_{idx}",
        use_container_width=True,
        type="primary" if is_current else "secondary",
    ):
        st.session_state["active_section"] = section_name
        st.rerun()

active_section = st.session_state["active_section"]
can_act = active_section in ROLE_ACTION_ACCESS[active_role]
access_badge = "Actionable" if can_act else "Read-Only"
st.caption(f"Active Role: **{active_role}** | Current Section: **{active_section}** | Access: **{access_badge}**")
if not can_act:
    st.info(
        f"Viewing **{active_section}** in read-only mode as **{active_role}**. "
        f"Switch to an authorized role or **Admin** to submit transactions here."
    )

if active_section == "Employer Onboarding & Batch Payroll":
    if st.session_state["notifications"]:
        st.markdown("#### Employer Notifications")
        for note in st.session_state["notifications"]:
            st.info(
                f"Worker submitted deliverable for stream `{note['stream']}`: "
                f"**{note['claimed_bps']} bps ({note['claimed_bps'] / 100:.1f}%)** — `{note['url']}`. "
                f"Review and approve in **Sentinel & Risk Controls**."
            )
    st.markdown("#### Create Escrow Payroll Stream")
    col_a, col_b = st.columns(2)
    with col_a:
        emp_kp_path = st.text_input(
            "Employer Keypair JSON Path",
            value=os.getenv("EMPLOYER_KEYPAIR_PATH", ""),
            key="emp_kp_path",
        )
        worker_pubkey_str = st.text_input(
            "Worker Pubkey",
            value="",
            placeholder="Base58 Solana public key",
            key="emp_worker_pk",
        )
        agent_pubkey_str = st.text_input(
            "Agent Authority Pubkey",
            value="",
            placeholder="Base58 Sentinel/QA authority key",
            key="emp_agent_pk",
        )
        stream_id = st.number_input("Stream ID", min_value=1, value=1, step=1)
    with col_b:
        base_sol = st.number_input("Base Escrow (SOL)", min_value=0.01, value=1.0, step=0.1)
        bonus_sol = st.number_input("Early Completion Bonus (SOL)", min_value=0.0, value=0.2, step=0.05)
        duration_days = st.number_input("Duration (Days)", min_value=1, value=30, step=1)
        crash_threshold_bps = st.number_input(
            "Crash Protection Threshold (bps)",
            min_value=100,
            value=1500,
            step=100,
            help="Market drop required to trigger emergency pro-rata release (100 bps = 1%).",
        )
        st.caption(f"Equivalent: **{crash_threshold_bps / 100:.1f}%** market drop ({crash_threshold_bps} bps)")
        auto_hedge_usdc = st.checkbox(
            "Auto-Hedge Payouts to USDC",
            value=True,
            help="Flags emergency payouts for downstream USDC stablecoin routing.",
        )

    task_spec_text = st.text_area(
        "Plain-English Task Specification",
        value="Implement Anchor payroll instructions.\nPass all 8 LiteSVM security tests.\nDeploy Devnet dashboard.",
        height=100,
    )
    spec_preview = decompose_job_spec(task_spec_text)
    st.caption(f"Deterministic `task_spec_hash`: `{spec_preview['task_spec_hash']}` ({len(spec_preview['criteria'])} criteria, {spec_preview['total_bps']} bps)")

    if st.button("Deploy Payroll Stream on Devnet", type="primary", disabled=not can_act):
        if not emp_kp_path or not worker_pubkey_str or not agent_pubkey_str:
            st.error("Provide Employer Keypair Path, Worker Pubkey, and Agent Authority Pubkey.")
        else:
            try:
                emp_kp = load_keypair_from_path(emp_kp_path)
                worker_pk = Pubkey.from_string(worker_pubkey_str.strip())
                agent_pk = Pubkey.from_string(agent_pubkey_str.strip())
                now = int(time.time())
                start_ts = now
                bonus_deadline = now + int(duration_days * 0.5 * 86_400)
                unlock_ts = now + int(duration_days * 86_400)
                amount_lamports = int(base_sol * LAMPORTS_PER_SOL)
                bonus_lamports = int(bonus_sol * LAMPORTS_PER_SOL)

                stream_pk, _ = Pubkey.find_program_address(
                    [b"stream", bytes(emp_kp.pubkey()), struct.pack("<Q", int(stream_id))],
                    program_id,
                )
                vault_pk, _ = Pubkey.find_program_address([b"vault", bytes(stream_pk)], program_id)
                ix_data = (
                    anchor_discriminator("create_stream")
                    + struct.pack(
                        "<QQQqqqH?",
                        int(stream_id),
                        amount_lamports,
                        bonus_lamports,
                        start_ts,
                        bonus_deadline,
                        unlock_ts,
                        int(crash_threshold_bps),
                        bool(auto_hedge_usdc),
                    )
                    + bytes.fromhex(spec_preview["task_spec_hash"])
                )
                ix = Instruction(
                    program_id=program_id,
                    accounts=[
                        AccountMeta(pubkey=emp_kp.pubkey(), is_signer=True, is_writable=True),
                        AccountMeta(pubkey=worker_pk, is_signer=False, is_writable=False),
                        AccountMeta(pubkey=agent_pk, is_signer=False, is_writable=False),
                        AccountMeta(pubkey=stream_pk, is_signer=False, is_writable=True),
                        AccountMeta(pubkey=vault_pk, is_signer=False, is_writable=True),
                        AccountMeta(pubkey=SYSTEM_PROGRAM_ID, is_signer=False, is_writable=False),
                    ],
                    data=ix_data,
                )
                sig = send_devnet_ix(rpc_url, emp_kp, ix)
                st.success(f"Stream `{stream_pk}` created. Tx: `{sig}`")
            except Exception as exc:
                st.error(f"Deployment failed: {exc}")

elif active_section == "Worker Deliverable & Payday Portal":
    st.markdown("#### Submit Deliverable Proof & Claim Payout")
    w_kp_path = st.text_input("Worker Keypair JSON Path", value="", key="worker_kp_path")
    w_stream_pk = st.text_input("PayrollStream PDA", value="", key="worker_stream_pk")
    w_employer_pk = st.text_input("Employer Pubkey (for final claim)", value="", key="worker_emp_pk")
    deliverable_url = st.text_input(
        "Deliverable URL or Commit Hash",
        value="https://github.com/org/repo/pull/1",
        help="Link to your completed work (GitHub PR, live URL, or commit hash).",
    )
    claimed_bps = st.number_input(
        "Claimed Completion (bps)",
        min_value=0,
        max_value=10000,
        value=10000,
        step=100,
        help="Type completion in basis points (0 to 10000 bps; 10000 bps = 100%).",
    )
    st.caption(f"Claiming **{claimed_bps / 100:.1f}%** ({claimed_bps} bps) of total milestone work. Submitting opens a 48-hour employer review window.")

    col_w1, col_w2 = st.columns(2)
    with col_w1:
        if st.button("Submit Work Proof", disabled=not can_act):
            if not w_kp_path or not w_stream_pk:
                st.error("Provide Worker Keypair Path and PayrollStream PDA.")
            else:
                try:
                    w_kp = load_keypair_from_path(w_kp_path)
                    stream_pk = Pubkey.from_string(w_stream_pk.strip())
                    proof_hash = hashlib.sha256(deliverable_url.encode("utf-8")).digest()
                    ix_data = anchor_discriminator("submit_work_proof") + proof_hash + struct.pack("<H", int(claimed_bps))
                    ix = Instruction(
                        program_id=program_id,
                        accounts=[
                            AccountMeta(pubkey=w_kp.pubkey(), is_signer=True, is_writable=False),
                            AccountMeta(pubkey=stream_pk, is_signer=False, is_writable=True),
                        ],
                        data=ix_data,
                    )
                    sig = send_devnet_ix(rpc_url, w_kp, ix)
                    st.session_state["notifications"].append(
                        {"stream": str(stream_pk), "claimed_bps": int(claimed_bps), "url": deliverable_url}
                    )
                    st.success(f"Work proof submitted (48h dispute window opened). Tx: `{sig}`")
                except Exception as exc:
                    st.error(f"Submission failed: {exc}")

    with col_w2:
        if st.button("Claim Remaining / Final Payout", disabled=not can_act):
            if not w_kp_path or not w_stream_pk or not w_employer_pk:
                st.error("Provide Worker Keypair Path, PayrollStream PDA, and Employer Pubkey.")
            else:
                try:
                    w_kp = load_keypair_from_path(w_kp_path)
                    stream_pk = Pubkey.from_string(w_stream_pk.strip())
                    emp_pk = Pubkey.from_string(w_employer_pk.strip())
                    vault_pk, _ = Pubkey.find_program_address([b"vault", bytes(stream_pk)], program_id)
                    ix = Instruction(
                        program_id=program_id,
                        accounts=[
                            AccountMeta(pubkey=w_kp.pubkey(), is_signer=True, is_writable=True),
                            AccountMeta(pubkey=emp_pk, is_signer=False, is_writable=True),
                            AccountMeta(pubkey=stream_pk, is_signer=False, is_writable=True),
                            AccountMeta(pubkey=vault_pk, is_signer=False, is_writable=True),
                            AccountMeta(pubkey=SYSTEM_PROGRAM_ID, is_signer=False, is_writable=False),
                        ],
                        data=anchor_discriminator("claim_remaining_or_final_payout"),
                    )
                    sig = send_devnet_ix(rpc_url, w_kp, ix)
                    st.success(f"Final payout settled. Tx: `{sig}`")
                except Exception as exc:
                    st.error(f"Claim failed: {exc}")

elif active_section == "Sentinel & Risk Controls":
    st.markdown("#### Sentinel Crash Evaluation, QA Approval & Dispute Controls")
    s_kp_path = st.text_input("Signer Keypair JSON Path (Agent or Employer)", value="", key="sent_kp_path")
    s_stream_pk = st.text_input("Target PayrollStream PDA", value="", key="sent_stream_pk")
    sim_crash_bps = st.number_input(
        "Simulated Crash Drawdown (bps)",
        min_value=0,
        value=2000,
        step=100,
        help="Simulated market drop in basis points (2000 bps = 20%).",
    )
    st.caption(f"Simulated crash: **{sim_crash_bps / 100:.1f}%** ({sim_crash_bps} bps)")
    qa_url = st.text_input("QA Deliverable URL", value="https://example.com", key="qa_url")
    qa_sim_bps = st.number_input(
        "QA Simulated Score (bps)",
        min_value=0,
        max_value=10000,
        value=10000,
        step=500,
        help="Verified completion score to approve on-chain (10000 bps = 100%).",
    )
    st.caption(f"QA approval score: **{qa_sim_bps / 100:.0f}%** ({qa_sim_bps} bps)")

    col_s1, col_s2, col_s3, col_s4 = st.columns(4)
    with col_s1:
        if st.button("Run QA Verification", disabled=not can_act):
            ok, msg = verify_authorship_and_timestamp(int(time.time()), 0, "11111111111111111111111111111111", None)
            qa_spec = decompose_job_spec(
                st.session_state.get(
                    "task_spec_text",
                    "Implement Anchor payroll instructions.\nPass all 8 LiteSVM security tests.\nDeploy Devnet dashboard.",
                )
            )
            res = evaluate_deliverable(qa_url, qa_spec["criteria"], simulate_score_bps=int(qa_sim_bps))
            st.json({"gate": msg, "evaluation": res})
    with col_s2:
        if st.button("Approve Work Proof (On-Chain)", disabled=not can_act):
            if not s_kp_path or not s_stream_pk:
                st.error("Provide Signer Keypair Path and Target PayrollStream PDA.")
            else:
                try:
                    kp = load_keypair_from_path(s_kp_path)
                    stream_pk = Pubkey.from_string(s_stream_pk.strip())
                    ix_data = anchor_discriminator("approve_work_proof") + struct.pack("<H", int(qa_sim_bps))
                    ix = Instruction(
                        program_id=program_id,
                        accounts=[
                            AccountMeta(pubkey=kp.pubkey(), is_signer=True, is_writable=False),
                            AccountMeta(pubkey=stream_pk, is_signer=False, is_writable=True),
                        ],
                        data=ix_data,
                    )
                    sig = send_devnet_ix(rpc_url, kp, ix)
                    st.success(f"Work proof approved at {qa_sim_bps} bps. Tx: `{sig}`")
                except Exception as exc:
                    st.error(f"Approval failed: {exc}")
    with col_s3:
        if st.button("Raise Dispute / Cancel Stream", disabled=not can_act):
            if not s_kp_path or not s_stream_pk:
                st.error("Provide Employer Keypair Path and Target PayrollStream PDA.")
            else:
                try:
                    kp = load_keypair_from_path(s_kp_path)
                    stream_pk = Pubkey.from_string(s_stream_pk.strip())
                    vault_pk, _ = Pubkey.find_program_address([b"vault", bytes(stream_pk)], program_id)
                    ix = Instruction(
                        program_id=program_id,
                        accounts=[
                            AccountMeta(pubkey=kp.pubkey(), is_signer=True, is_writable=True),
                            AccountMeta(pubkey=stream_pk, is_signer=False, is_writable=True),
                            AccountMeta(pubkey=vault_pk, is_signer=False, is_writable=True),
                            AccountMeta(pubkey=SYSTEM_PROGRAM_ID, is_signer=False, is_writable=False),
                        ],
                        data=anchor_discriminator("cancel_stream"),
                    )
                    sig = send_devnet_ix(rpc_url, kp, ix)
                    st.success(f"Stream cancelled and vault reclaimed. Tx: `{sig}`")
                except Exception as exc:
                    st.error(f"Cancel failed: {exc}")

    with st.expander("Emergency Release (Devnet)", expanded=False):
        s_worker_pk = st.text_input("Worker Pubkey (for Emergency Release)", value="", key="sent_worker_pk")
        if st.button("Execute Emergency Release", type="primary", disabled=not can_act):
            if not s_kp_path or not s_stream_pk or not s_worker_pk:
                st.error("Provide Agent Keypair Path, Target PayrollStream PDA, and Worker Pubkey.")
            else:
                try:
                    agent_kp = load_keypair_from_path(s_kp_path)
                    stream_pk = Pubkey.from_string(s_stream_pk.strip())
                    worker_pk = Pubkey.from_string(s_worker_pk.strip())
                    vault_pk, _ = Pubkey.find_program_address([b"vault", bytes(stream_pk)], program_id)
                    ix_data = (
                        anchor_discriminator("agent_emergency_release")
                        + struct.pack("<HB", int(sim_crash_bps), int(stress_score))
                    )
                    ix = Instruction(
                        program_id=program_id,
                        accounts=[
                            AccountMeta(pubkey=agent_kp.pubkey(), is_signer=True, is_writable=False),
                            AccountMeta(pubkey=worker_pk, is_signer=False, is_writable=True),
                            AccountMeta(pubkey=stream_pk, is_signer=False, is_writable=True),
                            AccountMeta(pubkey=vault_pk, is_signer=False, is_writable=True),
                            AccountMeta(pubkey=SYSTEM_PROGRAM_ID, is_signer=False, is_writable=False),
                        ],
                        data=ix_data,
                    )
                    sig = send_devnet_ix(rpc_url, agent_kp, ix)
                    st.success(f"Emergency release executed at {sim_crash_bps} bps. Tx: `{sig}`")
                except Exception as exc:
                    st.error(f"Emergency release failed: {exc}")

with st.expander("Security Threat Model & Multi-Tenant Scale"):
    st.markdown(
        """
        - **Monotonic Payout Accounting**: `delta = total_earned.checked_sub(released_lamports)` prevents replay drains across multiple `agent_emergency_release` calls.
        - **48-Hour Optimistic Dispute Window**: Worker submissions open a `172,800s` window; employers can call `raise_dispute` to freeze auto-vesting.
        - **Authorship & Timestamp Gates + Prompt-Injection Sandboxing**: `qa_sentinel.py` rejects pre-stream timestamps and isolates untrusted deliverable text inside `<untrusted_deliverable>` XML delimiters.
        - **Multi-Tenant Batch Scanning**: `igris_sentinel.py --scan-all-active` polls CoinGecko once and evaluates 50+ active `PayrollStream` PDAs with exponential-backoff RPC retries.
        """
    )
