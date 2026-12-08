#!/usr/bin/env python3
"""
AegisPay War Room Dashboard — Single-page Streamlit UI.

Displays live CoinGecko Solana market & DEX telemetry, active Devnet escrow
streams, an "Inject Flash-Crash Shock" demo button, and Solana Explorer Devnet
transaction links.
"""

import os
import sys
from pathlib import Path

import streamlit as st
from dotenv import load_dotenv
from solana.rpc.api import Client
from solders.pubkey import Pubkey

# Allow importing from ../agent
ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR / "agent"))

from aegis_sentinel import (  # noqa: E402
    DEFAULT_PROGRAM_ID,
    DEFAULT_RPC_URL,
    compute_pro_rata_split,
    compute_stress_score,
    fetch_coingecko_telemetry,
)

load_dotenv(ROOT_DIR / ".env")

st.set_page_config(
    page_title="AegisPay War Room",
    page_icon="🛡️",
    layout="wide",
)

st.title("🛡️ AegisPay — Autonomous Inflation- & Crash-Shielded Payroll")
st.caption("Solana Devnet Escrow + Autonomous CoinGecko Market & DEX Risk Sentinel")

api_key = os.getenv("COINGECKO_API_KEY", "")
rpc_url = os.getenv("SOLANA_RPC_URL", DEFAULT_RPC_URL)
program_id_str = os.getenv("AEGIS_PROGRAM_ID", DEFAULT_PROGRAM_ID)

if "shock_bps" not in st.session_state:
    st.session_state.shock_bps = None
if "last_tx_sig" not in st.session_state:
    st.session_state.last_tx_sig = None

# --- Top Controls ---
col_btn1, col_btn2, col_info = st.columns([1, 1, 2])
with col_btn1:
    if st.button("⚡ Inject Flash-Crash Shock (12.5%)", type="primary", use_container_width=True):
        st.session_state.shock_bps = 1250
with col_btn2:
    if st.button("🔄 Reset to Live Telemetry", use_container_width=True):
        st.session_state.shock_bps = None
with col_info:
    st.markdown(
        f"**Program:** [`{program_id_str}`](https://explorer.solana.com/address/{program_id_str}?cluster=devnet)  \n"
        f"**RPC:** `{rpc_url}`"
    )

st.divider()

# --- Live CoinGecko Telemetry & Stress Score ---
st.subheader("📊 Live CoinGecko Market & DEX Telemetry")
if api_key:
    try:
        telemetry = fetch_coingecko_telemetry(api_key)
    except Exception as exc:
        st.warning(f"CoinGecko API fetch failed ({exc}); using fallback telemetry.")
        telemetry = {
            "sol_price_usd": 0.0,
            "price_change_24h_pct": 0.0,
            "volume_24h_usd": 0.0,
            "dex_pool_liquidity_usd": 0.0,
            "dex_pool_price_change_1h_pct": 0.0,
            "source": "fallback",
        }
else:
    st.info("Set `COINGECKO_API_KEY` in `.env` for live CoinGecko Pro/Analyst telemetry.")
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

m1, m2, m3, m4 = st.columns(4)
m1.metric("SOL Price (USD)", f"${telemetry['sol_price_usd']:,.2f}", f"{telemetry['price_change_24h_pct']:+.2f}% (24h)")
m2.metric("24h Volume (USD)", f"${telemetry['volume_24h_usd'] / 1e9:,.2f}B")
m3.metric("Observed Drawdown", f"{drawdown_bps} bps", f"{drawdown_bps / 100:.2f}%")
m4.metric(
    "Stress Score (0–100)",
    f"{stress_score} / 100",
    "CRITICAL — TRIGGERED" if drawdown_bps >= 800 else "NOMINAL",
    delta_color="inverse" if drawdown_bps >= 800 else "normal",
)

if st.session_state.shock_bps is not None:
    st.error(
        f"🚨 **Flash-Crash Shock Active:** Observed drawdown `{drawdown_bps} bps` breaches "
        f"default `800 bps` threshold. Agent `agent_emergency_release` is armed!"
    )

# --- v2 Pro-Rata Two-Sided Protection Split ---
st.subheader("⚖️ v2 Two-Sided Protection: Pro-Rata Earned vs. Employer-Protected Split")
import time as _time
_now = int(_time.time())
split = compute_pro_rata_split(
    amount_lamports=1_000_000_000,
    start_timestamp=_now - 15 * 86_400,
    unlock_timestamp=_now + 15 * 86_400,
    now_timestamp=_now,
)
s1, s2, s3 = st.columns(3)
s1.metric("Worker Pro-Rata Earned", f"{split['earned_lamports'] / 1e9:.4f} SOL", f"{split['vested_pct']}% vested")
s2.metric("Employer-Protected Unearned", f"{split['employer_protected_unearned_lamports'] / 1e9:.4f} SOL", "Locked / Reclaimable")
s3.metric("Total Escrowed Stream", f"{split['total_lamports'] / 1e9:.4f} SOL", "30-Day Linear Vesting")
reasoning["pro_rata_split"] = split

with st.expander("🧠 Agent JSON Reasoning Log", expanded=False):
    st.json(reasoning)

st.divider()

# --- Active Devnet Escrow Streams ---
st.subheader("🔐 Active Solana Devnet Escrow Streams")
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
                    "Lamports": acc.account.lamports,
                    "Data Bytes": len(acc.account.data),
                    "Explorer": f"https://explorer.solana.com/address/{pk}?cluster=devnet",
                }
            )
        st.dataframe(rows, use_container_width=True)
    else:
        st.info("No on-chain `PayrollStream` accounts found on Devnet yet.")
except Exception as exc:
    st.warning(f"Could not query Devnet RPC: {exc}")

if st.session_state.last_tx_sig:
    sig = st.session_state.last_tx_sig
    st.success(
        f"Last Emergency Release Tx: [`{sig}`](https://explorer.solana.com/tx/{sig}?cluster=devnet)"
    )

st.divider()
st.caption("Data powered by CoinGecko API • Built with Anchor 1.2.2 & LiteSVM on Solana Devnet")
