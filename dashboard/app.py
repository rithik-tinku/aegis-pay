#!/usr/bin/env python3
"""
AegisPay War Room Dashboard — Institutional Fintech UI.

Displays live CoinGecko Solana market & DEX telemetry, pro-rata two-sided
escrow protection metrics, active Devnet escrow streams, and deterministic
flash-crash simulation controls.
"""

import os
import sys
import time
from pathlib import Path

import streamlit as st
from dotenv import load_dotenv
from solana.rpc.api import Client
from solders.pubkey import Pubkey

# Allow importing from ../agent
ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR / "agent"))

from aegis_sentinel import (  # noqa: E402
    DEFAULT_RPC_URL,
    compute_pro_rata_split,
    compute_stress_score,
    fetch_coingecko_telemetry,
)

load_dotenv(ROOT_DIR / ".env")

DEVNET_PROGRAM_ID = "14USbwXUXPVBrmbUmXq1nmxJB1TW4VqeASdwromDuEZH"

st.set_page_config(
    page_title="AegisPay | Autonomous Payroll Protocol",
    layout="wide",
    initial_sidebar_state="collapsed",
)

# --- Institutional Theme & Typography ---
st.markdown(
    """
    <style>
    @import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&family=JetBrains+Mono:wght@400;500;600&display=swap');

    html, body, [class*="css"] {
        font-family: 'Inter', -apple-system, BlinkMacSystemFont, sans-serif;
        background-color: #0B0F19;
        color: #F9FAFB;
    }

    .stApp {
        background-color: #0B0F19;
    }

    .block-container {
        padding-top: 2rem;
        padding-bottom: 2.5rem;
        max-width: 1280px;
    }

    /* Elevated card containers */
    div[data-testid="stVerticalBlockBorderWrapper"] {
        background-color: #111827;
        border: 1px solid #1F2937 !important;
        border-radius: 8px;
        padding: 1.25rem 1.5rem;
        margin-bottom: 1rem;
    }

    /* Metric styling */
    div[data-testid="stMetricValue"] {
        font-family: 'JetBrains Mono', monospace;
        font-size: 1.65rem;
        font-weight: 600;
        color: #F9FAFB;
    }

    div[data-testid="stMetricLabel"] {
        font-size: 0.8rem;
        font-weight: 500;
        text-transform: uppercase;
        letter-spacing: 0.04em;
        color: #9CA3AF;
    }

    /* Buttons */
    div.stButton > button[kind="primary"] {
        background-color: #2563EB;
        border: 1px solid #2563EB;
        color: #F9FAFB;
        font-weight: 500;
        height: 2.75rem;
        border-radius: 6px;
    }

    div.stButton > button[kind="primary"]:hover {
        background-color: #1D4ED8;
        border-color: #1D4ED8;
    }

    div.stButton > button[kind="secondary"] {
        background-color: #111827;
        border: 1px solid #374151;
        color: #F9FAFB;
        font-weight: 500;
        height: 2.75rem;
        border-radius: 6px;
    }

    div.stButton > button[kind="secondary"]:hover {
        border-color: #6B7280;
    }

    /* Header & Badges */
    .aegis-header {
        display: flex;
        justify-content: space-between;
        align-items: flex-start;
        padding-bottom: 1.25rem;
        border-bottom: 1px solid #1F2937;
        margin-bottom: 1.5rem;
    }

    .aegis-title {
        font-size: 1.75rem;
        font-weight: 700;
        letter-spacing: -0.02em;
        color: #F9FAFB;
        margin: 0;
        line-height: 1.2;
    }

    .aegis-subtitle {
        font-size: 0.9rem;
        color: #9CA3AF;
        margin-top: 0.35rem;
    }

    .aegis-pill {
        background-color: #111827;
        border: 1px solid #1F2937;
        border-radius: 6px;
        padding: 0.5rem 0.85rem;
        font-family: 'JetBrains Mono', monospace;
        font-size: 0.78rem;
        color: #9CA3AF;
        text-align: right;
    }

    .aegis-pill strong {
        color: #F9FAFB;
    }

    .status-badge-nominal {
        display: inline-block;
        background-color: rgba(5, 150, 105, 0.15);
        color: #34D399;
        border: 1px solid #059669;
        border-radius: 4px;
        padding: 0.15rem 0.5rem;
        font-family: 'JetBrains Mono', monospace;
        font-size: 0.72rem;
        font-weight: 600;
        letter-spacing: 0.05em;
    }

    .status-badge-triggered {
        display: inline-block;
        background-color: rgba(220, 38, 38, 0.15);
        color: #F87171;
        border: 1px solid #DC2626;
        border-radius: 4px;
        padding: 0.15rem 0.5rem;
        font-family: 'JetBrains Mono', monospace;
        font-size: 0.72rem;
        font-weight: 600;
        letter-spacing: 0.05em;
    }

    .section-heading {
        font-size: 0.95rem;
        font-weight: 600;
        color: #F9FAFB;
        margin-bottom: 0.75rem;
        letter-spacing: -0.01em;
    }

    .metric-note {
        font-size: 0.78rem;
        color: #9CA3AF;
        margin-top: -0.35rem;
    }

    .aegis-footer {
        margin-top: 2rem;
        padding-top: 1rem;
        border-top: 1px solid #1F2937;
        font-size: 0.78rem;
        color: #6B7280;
        display: flex;
        justify-content: space-between;
    }
    </style>
    """,
    unsafe_allow_html=True,
)

api_key = os.getenv("COINGECKO_API_KEY", "")
rpc_url = os.getenv("SOLANA_RPC_URL", DEFAULT_RPC_URL)
program_id_str = os.getenv("AEGIS_PROGRAM_ID", DEVNET_PROGRAM_ID)

if "shock_bps" not in st.session_state:
    st.session_state.shock_bps = None

# --- 1. Top Header Bar ---
st.markdown(
    f"""
    <div class="aegis-header">
        <div>
            <h1 class="aegis-title">AegisPay</h1>
            <div class="aegis-subtitle">Autonomous Crash-Shielded Payroll Protocol on Solana Devnet</div>
        </div>
        <div class="aegis-pill">
            <div>Cluster: <strong>Devnet</strong></div>
            <div>Program: <a href="https://explorer.solana.com/address/{program_id_str}?cluster=devnet" target="_blank" style="color:#60A5FA;text-decoration:none;">{program_id_str}</a></div>
        </div>
    </div>
    """,
    unsafe_allow_html=True,
)

# --- 2. Control & Simulation Strip ---
col_btn1, col_btn2 = st.columns(2, gap="medium")
with col_btn1:
    if st.button("Simulate Flash Crash (12.5%)", type="primary", width="stretch"):
        st.session_state.shock_bps = 1250
with col_btn2:
    if st.button("Reset to Live Market Data", type="secondary", width="stretch"):
        st.session_state.shock_bps = None

# --- Fetch Telemetry ---
if api_key:
    try:
        telemetry = fetch_coingecko_telemetry(api_key)
    except Exception:
        telemetry = {
            "sol_price_usd": 0.0,
            "price_change_24h_pct": 0.0,
            "volume_24h_usd": 0.0,
            "dex_pool_liquidity_usd": 0.0,
            "dex_pool_price_change_1h_pct": 0.0,
            "source": "fallback",
        }
else:
    telemetry = {
        "sol_price_usd": 182.40,
        "price_change_24h_pct": -2.15,
        "volume_24h_usd": 3_420_000_000.0,
        "dex_pool_liquidity_usd": 42_500_000.0,
        "dex_pool_price_change_1h_pct": -0.65,
        "source": "demo-offline",
    }

drawdown_bps, stress_score, reasoning = compute_stress_score(
    telemetry, simulate_crash_bps=st.session_state.shock_bps
)
is_triggered = drawdown_bps >= 800

# --- 3. Market & DEX Risk Telemetry Card ---
with st.container(border=True):
    badge_html = (
        '<span class="status-badge-triggered">TRIGGERED</span>'
        if is_triggered
        else '<span class="status-badge-nominal">NOMINAL</span>'
    )
    st.markdown(
        f'<div class="section-heading">Market &amp; DEX Risk Telemetry &nbsp; {badge_html}</div>',
        unsafe_allow_html=True,
    )

    m1, m2, m3, m4 = st.columns(4, gap="medium")
    m1.metric(
        "SOL Spot Price",
        f"${telemetry['sol_price_usd']:,.2f}",
        f"{telemetry['price_change_24h_pct']:+.2f}% (24h)",
    )
    m2.metric(
        "24h Trading Volume",
        f"${telemetry['volume_24h_usd'] / 1e9:,.2f}B",
    )
    m3.metric(
        "Observed Drawdown",
        f"{drawdown_bps} bps",
        f"{drawdown_bps / 100:.2f}%",
    )
    m4.metric(
        "Composite Stress Score",
        f"{stress_score} / 100",
        "TRIGGERED" if is_triggered else "NOMINAL",
        delta_color="inverse" if is_triggered else "normal",
    )

    if is_triggered:
        st.error(
            f"Threshold breached: observed drawdown ({drawdown_bps} bps) exceeds 800 bps limit. "
            "Autonomous emergency release is armed."
        )

# --- 4. Two-Sided Escrow Protection Card ---
with st.container(border=True):
    st.markdown(
        '<div class="section-heading">Two-Sided Escrow Protection (30-Day Linear Vesting)</div>',
        unsafe_allow_html=True,
    )
    now_ts = int(time.time())
    split = compute_pro_rata_split(
        amount_lamports=1_000_000_000,
        start_timestamp=now_ts - 15 * 86_400,
        unlock_timestamp=now_ts + 15 * 86_400,
        now_timestamp=now_ts,
    )
    reasoning["pro_rata_split"] = split

    s1, s2, s3 = st.columns(3, gap="medium")
    with s1:
        st.metric(
            "Worker Earned Allocation",
            f"{split['earned_lamports'] / 1e9:.4f} SOL",
            f"{split['vested_pct']}% vested",
        )
        st.markdown(
            '<div class="metric-note">Pro-rata accrued compensation released immediately upon crash trigger.</div>',
            unsafe_allow_html=True,
        )
    with s2:
        st.metric(
            "Employer Retained Allocation",
            f"{split['employer_protected_unearned_lamports'] / 1e9:.4f} SOL",
            "Locked in vault",
        )
        st.markdown(
            '<div class="metric-note">Unearned balance remains protected in the vault and reclaimable via cancel_stream.</div>',
            unsafe_allow_html=True,
        )
    with s3:
        st.metric(
            "Total Stream Escrow",
            f"{split['total_lamports'] / 1e9:.4f} SOL",
            "1,000,000,000 lamports",
        )
        st.markdown(
            '<div class="metric-note">Total initial principal deposited into the program-derived vault PDA.</div>',
            unsafe_allow_html=True,
        )

    with st.expander("Agent JSON Reasoning Log", expanded=False):
        st.json(reasoning)

# --- 5. On-Chain Devnet Escrow Ledger ---
with st.container(border=True):
    st.markdown(
        '<div class="section-heading">On-Chain Devnet Escrow Ledger</div>',
        unsafe_allow_html=True,
    )
    try:
        client = Client(rpc_url)
        resp = client.get_program_accounts(Pubkey.from_string(program_id_str))
        accounts = resp.value
        if accounts:
            rows = []
            for acc in accounts:
                pk = str(acc.pubkey)
                rows.append(
                    {
                        "Stream PDA": pk,
                        "Escrow (SOL)": round(acc.account.lamports / 1e9, 6),
                        "Account Size (Bytes)": len(acc.account.data),
                        "Status": "Active / On-Chain",
                        "Explorer": f"https://explorer.solana.com/address/{pk}?cluster=devnet",
                    }
                )
            st.dataframe(
                rows,
                width="stretch",
                hide_index=True,
                column_config={
                    "Explorer": st.column_config.LinkColumn(
                        "Explorer",
                        display_text="View on Explorer",
                    ),
                    "Escrow (SOL)": st.column_config.NumberColumn(format="%.6f"),
                },
            )
        else:
            st.info("No on-chain PayrollStream accounts found on Devnet.")
    except Exception as exc:
        st.warning(f"Unable to query Devnet RPC: {exc}")

# --- Footer ---
st.markdown(
    """
    <div class="aegis-footer">
        <span>Data powered by CoinGecko API</span>
        <span>Anchor 1.2.2 | LiteSVM 0.15.0 | Solana Devnet</span>
    </div>
    """,
    unsafe_allow_html=True,
)
