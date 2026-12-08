#!/usr/bin/env python3
"""
AegisPay Sentinel — Autonomous CoinGecko Analyst Agent for Solana Devnet.

Queries CoinGecko Analyst/Pro API (`x-cg-pro-api-key`) for Solana market & DEX pool
telemetry, computes a 0-100 Downside Volatility & Liquidity Stress Score, logs
structured JSON reasoning, and triggers `agent_emergency_release` on Solana Devnet
when observed drawdown breaches a stream's `crash_threshold_bps`.
"""

import argparse
import hashlib
import json
import os
import struct
import sys
import time
from datetime import datetime, timezone
from typing import Any, Dict, Optional, Tuple

import httpx
from dotenv import load_dotenv
from solana.rpc.api import Client
from solana.rpc.types import TxOpts
from solders.instruction import AccountMeta, Instruction
from solders.keypair import Keypair
from solders.message import Message
from solders.pubkey import Pubkey
from solders.system_program import ID as SYSTEM_PROGRAM_ID
from solders.transaction import Transaction

load_dotenv()

COINGECKO_PRO_BASE = "https://pro-api.coingecko.com/api/v3"
DEFAULT_PROGRAM_ID = "Feo5UVvnjzD3a71AgmZFChJTGjNmBxi24L81nz3G2gdy"
DEFAULT_RPC_URL = "https://api.devnet.solana.com"


def anchor_discriminator(ix_name: str) -> bytes:
    """Compute Anchor's 8-byte instruction discriminator."""
    return hashlib.sha256(f"global:{ix_name}".encode("utf-8")).digest()[:8]


def fetch_coingecko_telemetry(api_key: str) -> Dict[str, Any]:
    """Fetch Solana market data and top Solana DEX pool metrics from CoinGecko Pro API."""
    headers = {"x-cg-pro-api-key": api_key, "accept": "application/json"}
    telemetry: Dict[str, Any] = {
        "sol_price_usd": 0.0,
        "price_change_24h_pct": 0.0,
        "volume_24h_usd": 0.0,
        "dex_pool_liquidity_usd": 0.0,
        "dex_pool_price_change_1h_pct": 0.0,
        "source": "coingecko-pro-api",
    }

    with httpx.Client(timeout=15.0) as client:
        # 1. Solana market data
        market_resp = client.get(
            f"{COINGECKO_PRO_BASE}/coins/solana",
            headers=headers,
            params={
                "localization": "false",
                "tickers": "false",
                "market_data": "true",
                "community_data": "false",
                "developer_data": "false",
            },
        )
        market_resp.raise_for_status()
        market_data = market_resp.json().get("market_data", {})
        telemetry["sol_price_usd"] = float(market_data.get("current_price", {}).get("usd", 0.0))
        telemetry["price_change_24h_pct"] = float(
            market_data.get("price_change_percentage_24h", 0.0) or 0.0
        )
        telemetry["volume_24h_usd"] = float(market_data.get("total_volume", {}).get("usd", 0.0))

        # 2. Solana on-chain DEX pool data (top trending/liquid pool)
        try:
            dex_resp = client.get(
                f"{COINGECKO_PRO_BASE}/onchain/networks/solana/pools",
                headers=headers,
                params={"page": 1},
            )
            if dex_resp.status_code == 200:
                pools = dex_resp.json().get("data", [])
                if pools:
                    attrs = pools[0].get("attributes", {})
                    telemetry["dex_pool_liquidity_usd"] = float(
                        attrs.get("reserve_in_usd") or 0.0
                    )
                    price_changes = attrs.get("price_change_percentage", {})
                    telemetry["dex_pool_price_change_1h_pct"] = float(
                        price_changes.get("h1") or 0.0
                    )
        except httpx.HTTPError:
            # Non-fatal if onchain endpoint is unavailable on plan
            pass

    return telemetry


def compute_pro_rata_split(
    amount_lamports: int,
    start_timestamp: int,
    unlock_timestamp: int,
    now_timestamp: Optional[int] = None,
) -> Dict[str, Any]:
    """Compute v2 pro-rata earned lamports vs. employer-protected unearned lamports."""
    now = int(time.time()) if now_timestamp is None else now_timestamp
    if now <= start_timestamp or unlock_timestamp <= start_timestamp:
        earned = 0
    elif now >= unlock_timestamp:
        earned = amount_lamports
    else:
        elapsed = now - start_timestamp
        duration = unlock_timestamp - start_timestamp
        earned = (amount_lamports * elapsed) // duration

    retained = max(0, amount_lamports - earned)
    vested_pct = round((earned / amount_lamports) * 100.0, 2) if amount_lamports > 0 else 0.0
    return {
        "total_lamports": amount_lamports,
        "earned_lamports": earned,
        "employer_protected_unearned_lamports": retained,
        "vested_pct": vested_pct,
    }


def compute_stress_score(
    telemetry: Dict[str, Any], simulate_crash_bps: Optional[int] = None
) -> Tuple[int, int, Dict[str, Any]]:
    """
    Compute (observed_drawdown_bps, stress_score_0_to_100, reasoning_dict).

    If `simulate_crash_bps` is provided, it deterministically overrides the
    observed drawdown for testing/demo purposes.
    """
    if simulate_crash_bps is not None:
        observed_drawdown_bps = max(0, int(simulate_crash_bps))
        drawdown_pct = observed_drawdown_bps / 100.0
    else:
        change_24h = telemetry.get("price_change_24h_pct", 0.0)
        change_1h = telemetry.get("dex_pool_price_change_1h_pct", 0.0)
        worst_drop_pct = abs(min(0.0, change_24h, change_1h))
        observed_drawdown_bps = int(round(worst_drop_pct * 100))
        drawdown_pct = worst_drop_pct

    # Downside Volatility component (0-65 pts): 15% drawdown => 65 pts
    volatility_component = min(65.0, (drawdown_pct / 15.0) * 65.0)

    # Liquidity Stress component (0-35 pts): lower DEX reserve => higher stress
    liq_usd = telemetry.get("dex_pool_liquidity_usd", 0.0)
    if liq_usd <= 0:
        liquidity_component = 20.0
    elif liq_usd < 1_000_000:
        liquidity_component = 35.0
    elif liq_usd < 10_000_000:
        liquidity_component = 15.0
    else:
        liquidity_component = 5.0

    stress_score = int(min(100, round(volatility_component + liquidity_component)))

    reasoning = {
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "simulated": simulate_crash_bps is not None,
        "observed_drawdown_bps": observed_drawdown_bps,
        "stress_score": stress_score,
        "components": {
            "volatility_pts": round(volatility_component, 2),
            "liquidity_pts": round(liquidity_component, 2),
        },
        "telemetry": telemetry,
    }
    return observed_drawdown_bps, stress_score, reasoning


def send_emergency_release(
    rpc_url: str,
    program_id_str: str,
    agent_keypair: Keypair,
    stream_pubkey: Pubkey,
    worker_pubkey: Pubkey,
    observed_drawdown_bps: int,
    stress_score: int,
) -> str:
    """Build, sign, and send `agent_emergency_release` to Solana Devnet."""
    program_id = Pubkey.from_string(program_id_str)
    vault_pda, _ = Pubkey.find_program_address(
        [b"vault", bytes(stream_pubkey)], program_id
    )

    ix_data = anchor_discriminator("agent_emergency_release") + struct.pack(
        "<HB", observed_drawdown_bps, stress_score
    )

    accounts = [
        AccountMeta(pubkey=agent_keypair.pubkey(), is_signer=True, is_writable=False),
        AccountMeta(pubkey=worker_pubkey, is_signer=False, is_writable=True),
        AccountMeta(pubkey=stream_pubkey, is_signer=False, is_writable=True),
        AccountMeta(pubkey=vault_pda, is_signer=False, is_writable=True),
        AccountMeta(pubkey=SYSTEM_PROGRAM_ID, is_signer=False, is_writable=False),
    ]

    ix = Instruction(program_id=program_id, accounts=accounts, data=ix_data)
    client = Client(rpc_url)
    blockhash = client.get_latest_blockhash().value.blockhash
    msg = Message.new_with_blockhash([ix], agent_keypair.pubkey(), blockhash)
    tx = Transaction([agent_keypair], msg, blockhash)
    resp = client.send_transaction(tx, opts=TxOpts(skip_preflight=False))
    return str(resp.value)


def load_agent_keypair() -> Keypair:
    """Load agent Keypair from AGENT_PRIVATE_KEY_JSON env var or default Solana CLI path."""
    raw_json = os.getenv("AGENT_PRIVATE_KEY_JSON")
    if raw_json:
        secret = json.loads(raw_json)
        return Keypair.from_bytes(bytes(secret))

    keypair_path = os.path.expanduser(
        os.getenv("AGENT_KEYPAIR_PATH", "~/.config/solana/id.json")
    )
    with open(keypair_path, "r", encoding="utf-8") as f:
        secret = json.load(f)
    return Keypair.from_bytes(bytes(secret))


def main() -> None:
    parser = argparse.ArgumentParser(description="AegisPay CoinGecko Sentinel Agent")
    parser.add_argument("--stream", help="PayrollStream PDA pubkey", default=os.getenv("STREAM_PUBKEY"))
    parser.add_argument("--worker", help="Worker pubkey", default=os.getenv("WORKER_PUBKEY"))
    parser.add_argument(
        "--threshold-bps",
        type=int,
        default=int(os.getenv("CRASH_THRESHOLD_BPS", "800")),
        help="Crash threshold in bps (default: 800 = 8%%)",
    )
    parser.add_argument(
        "--simulate-crash-bps",
        type=int,
        default=None,
        help="Deterministically simulate a flash-crash drawdown in bps",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Compute stress score and log JSON without sending a Solana transaction",
    )
    args = parser.parse_args()

    api_key = os.getenv("COINGECKO_API_KEY", "")
    if api_key:
        telemetry = fetch_coingecko_telemetry(api_key)
    else:
        telemetry = {
            "sol_price_usd": 0.0,
            "price_change_24h_pct": 0.0,
            "volume_24h_usd": 0.0,
            "dex_pool_liquidity_usd": 0.0,
            "dex_pool_price_change_1h_pct": 0.0,
            "source": "offline-fallback",
        }

    drawdown_bps, stress_score, reasoning = compute_stress_score(
        telemetry, simulate_crash_bps=args.simulate_crash_bps
    )
    reasoning["pro_rata_split"] = compute_pro_rata_split(
        amount_lamports=int(os.getenv("STREAM_AMOUNT_LAMPORTS", "1000000000")),
        start_timestamp=int(os.getenv("STREAM_START_TS", str(int(time.time()) - 15 * 86400))),
        unlock_timestamp=int(os.getenv("STREAM_UNLOCK_TS", str(int(time.time()) + 15 * 86400))),
    )
    triggered = drawdown_bps >= args.threshold_bps
    reasoning["threshold_bps"] = args.threshold_bps
    reasoning["triggered"] = triggered

    if triggered and not args.dry_run:
        if not args.stream or not args.worker:
            reasoning["error"] = "STREAM_PUBKEY and WORKER_PUBKEY are required to send tx"
            print(json.dumps(reasoning, indent=2))
            sys.exit(1)

        agent_kp = load_agent_keypair()
        sig = send_emergency_release(
            rpc_url=os.getenv("SOLANA_RPC_URL", DEFAULT_RPC_URL),
            program_id_str=os.getenv("AEGIS_PROGRAM_ID", DEFAULT_PROGRAM_ID),
            agent_keypair=agent_kp,
            stream_pubkey=Pubkey.from_string(args.stream),
            worker_pubkey=Pubkey.from_string(args.worker),
            observed_drawdown_bps=drawdown_bps,
            stress_score=stress_score,
        )
        reasoning["tx_signature"] = sig
        reasoning["explorer_url"] = f"https://explorer.solana.com/tx/{sig}?cluster=devnet"

    print(json.dumps(reasoning, indent=2))


if __name__ == "__main__":
    main()
