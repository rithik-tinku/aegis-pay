#!/usr/bin/env python3
"""
IgrisPay Sentinel — CoinGecko Market Telemetry & Escalation Agent for Solana Devnet.

Queries CoinGecko Analyst/Pro API (`x-cg-pro-api-key`) for Solana market & DEX pool
telemetry, computes a 0-100 Downside Volatility & Liquidity Stress Score, logs
structured JSON reasoning, and triggers `agent_emergency_release` or Layer 2
uncontested-work auto-advance on Solana Devnet with exponential-backoff RPC retries.
"""

import argparse
import base64
import hashlib
import json
import os
import struct
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import httpx
from dotenv import load_dotenv
from solana.rpc.api import Client
from solana.rpc.types import MemcmpOpts
from solders.instruction import AccountMeta, Instruction
from solders.keypair import Keypair
from solders.message import Message
from solders.pubkey import Pubkey
from solders.system_program import ID as SYSTEM_PROGRAM_ID
from solders.transaction import Transaction

load_dotenv()

COINGECKO_PRO_BASE = "https://pro-api.coingecko.com/api/v3"
DEFAULT_PROGRAM_ID = "14USbwXUXPVBrmbUmXq1nmxJB1TW4VqeASdwromDuEZH"
DEFAULT_RPC_URL = "https://api.devnet.solana.com"


def anchor_discriminator(ix_name: str) -> bytes:
    """Compute Anchor's 8-byte instruction discriminator."""
    return hashlib.sha256(f"global:{ix_name}".encode("utf-8")).digest()[:8]


def rpc_call_with_backoff(fn, max_retries: int = 5, base_delay: float = 0.75):
    """Executes a Solana RPC call with exponential backoff on 429/transient errors."""
    for attempt in range(max_retries):
        try:
            return fn()
        except Exception as exc:
            msg = str(exc).lower()
            is_retryable = "429" in msg or "rate" in msg or "timeout" in msg or "too many" in msg
            if not is_retryable or attempt == max_retries - 1:
                raise
            time.sleep(base_delay * (2 ** attempt))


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
                        attrs.get("reserve_in_usd", 0.0) or 0.0
                    )
                    telemetry["dex_pool_price_change_1h_pct"] = float(
                        attrs.get("price_change_percentage", {}).get("h1", 0.0) or 0.0
                    )
        except Exception:
            pass

    return telemetry


def compute_stress_score(telemetry: Dict[str, Any], simulate_crash_bps: Optional[int] = None) -> Tuple[int, int]:
    """
    Computes (observed_drawdown_bps, stress_score_0_to_100) from CoinGecko telemetry
    or deterministic crash simulation.
    """
    if simulate_crash_bps is not None:
        dd_bps = max(0, simulate_crash_bps)
        score = min(100, max(10, dd_bps // 25))
        return dd_bps, score

    change_24h = float(telemetry.get("price_change_24h_pct", 0.0))
    change_1h = float(telemetry.get("dex_pool_price_change_1h_pct", 0.0))
    worst_drop_pct = max(0.0, -change_24h, -change_1h)
    dd_bps = int(round(worst_drop_pct * 100))
    score = min(100, int(round(worst_drop_pct * 4.5)))
    return dd_bps, score


def trigger_emergency_release(
    client: Client,
    program_id: Pubkey,
    agent_kp: Keypair,
    stream_pk: Pubkey,
    worker_pk: Pubkey,
    observed_drawdown_bps: int,
    stress_score: int,
) -> str:
    """Sends `agent_emergency_release(observed_drawdown_bps, stress_score)` with backoff."""
    vault_pk, _ = Pubkey.find_program_address([b"vault", bytes(stream_pk)], program_id)
    ix_data = (
        anchor_discriminator("agent_emergency_release")
        + struct.pack("<HB", observed_drawdown_bps, stress_score)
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
    bh_resp = rpc_call_with_backoff(lambda: client.get_latest_blockhash())
    recent_bh = bh_resp.value.blockhash
    msg = Message.new_with_blockhash([ix], agent_kp.pubkey(), recent_bh)
    tx = Transaction([agent_kp], msg, recent_bh)
    sig_resp = rpc_call_with_backoff(lambda: client.send_transaction(tx))
    return str(sig_resp.value)


def scan_all_active_streams(
    client: Client,
    program_id: Pubkey,
    agent_kp: Keypair,
    observed_drawdown_bps: int,
    stress_score: int,
    dry_run: bool = False,
) -> List[Dict[str, Any]]:
    """
    Batch-scans all PayrollStream accounts for the program from a single CoinGecko poll
    (supports 50+ multi-tenant streams without redundant API calls).
    """
    disc = hashlib.sha256(b"account:PayrollStream").digest()[:8]
    resp = rpc_call_with_backoff(
        lambda: client.get_program_accounts(
            program_id,
            filters=[MemcmpOpts(offset=0, bytes=base64.b64encode(disc).decode("ascii"))],
        )
    )
    results: List[Dict[str, Any]] = []
    for item in resp.value:
        data = bytes(item.account.data)
        if len(data) < 251:
            continue
        worker_pk = Pubkey.from_bytes(data[40:72])
        agent_pk = Pubkey.from_bytes(data[72:104])
        crash_threshold_bps = struct.unpack_from("<H", data, 160)[0]
        verified_work_bps = struct.unpack_from("<H", data, 162)[0]
        pending_work_bps = struct.unpack_from("<H", data, 164)[0]
        dispute_window_ends_at = struct.unpack_from("<q", data, 174)[0]
        disputed = bool(data[182])
        status = data[248]
        # Skip Completed (2) or Cancelled (3) streams
        if status in (2, 3):
            continue
        if agent_pk != agent_kp.pubkey():
            continue
        now_ts = int(time.time())
        if (
            pending_work_bps > verified_work_bps
            and not disputed
            and dispute_window_ends_at > 0
            and now_ts >= dispute_window_ends_at
            and not dry_run
        ):
            try:
                from qa_sentinel import submit_approve_work_proof  # type: ignore

                adv_sig = submit_approve_work_proof(
                    str(client._provider.endpoint_uri),
                    os.getenv("AGENT_KEYPAIR_PATH", ""),
                    str(item.pubkey),
                    pending_work_bps,
                )
                results.append({"stream": str(item.pubkey), "layer2_auto_advance_tx": adv_sig})
            except Exception as exc:
                results.append({"stream": str(item.pubkey), "layer2_error": str(exc)})
        if observed_drawdown_bps < crash_threshold_bps:
            continue
        if dry_run:
            results.append({"stream": str(item.pubkey), "status": "would_trigger"})
            continue
        try:
            sig = trigger_emergency_release(
                client,
                program_id,
                agent_kp,
                item.pubkey,
                worker_pk,
                observed_drawdown_bps,
                stress_score,
            )
            results.append({"stream": str(item.pubkey), "tx": sig})
        except Exception as e:
            results.append({"stream": str(item.pubkey), "error": str(e)})
    return results


def main() -> None:
    parser = argparse.ArgumentParser(description="IgrisPay Sentinel")
    parser.add_argument("--stream", default="", help="Single PayrollStream PDA")
    parser.add_argument("--worker", default="", help="Worker pubkey for single stream")
    parser.add_argument("--scan-all-active", action="store_true", help="Batch scan all active streams")
    parser.add_argument("--simulate-crash-bps", type=int, default=None)
    parser.add_argument("--rpc-url", default=os.getenv("SOLANA_RPC_URL", DEFAULT_RPC_URL))
    parser.add_argument("--program-id", default=os.getenv("IGRIS_PROGRAM_ID") or os.getenv("AEGIS_PROGRAM_ID", DEFAULT_PROGRAM_ID))
    parser.add_argument("--keypair", default=os.getenv("AGENT_KEYPAIR_PATH", ""))
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    api_key = os.getenv("COINGECKO_PRO_API_KEY", "")
    if api_key and args.simulate_crash_bps is None:
        telemetry = fetch_coingecko_telemetry(api_key)
    else:
        telemetry = {
            "sol_price_usd": 140.0,
            "price_change_24h_pct": -18.5 if args.simulate_crash_bps else 0.0,
            "dex_pool_price_change_1h_pct": 0.0,
            "source": "simulated" if args.simulate_crash_bps is not None else "fallback",
        }

    dd_bps, stress_score = compute_stress_score(telemetry, args.simulate_crash_bps)
    log_entry = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "observed_drawdown_bps": dd_bps,
        "stress_score": stress_score,
        "telemetry": telemetry,
    }
    print(json.dumps(log_entry, indent=2))

    if args.dry_run or not args.keypair:
        print("[SENTINEL] Dry-run / no keypair provided; skipping on-chain execution.")
        return

    with open(args.keypair, "r", encoding="utf-8") as f:
        agent_kp = Keypair.from_bytes(bytes(json.load(f)))

    client = Client(args.rpc_url)
    program_id = Pubkey.from_string(args.program_id)

    if args.scan_all_active:
        batch_res = scan_all_active_streams(
            client, program_id, agent_kp, dd_bps, stress_score, dry_run=args.dry_run
        )
        print(json.dumps({"batch_results": batch_res}, indent=2))
    elif args.stream and args.worker:
        sig = trigger_emergency_release(
            client,
            program_id,
            agent_kp,
            Pubkey.from_string(args.stream),
            Pubkey.from_string(args.worker),
            dd_bps,
            stress_score,
        )
        print(f"[SENTINEL] agent_emergency_release tx: {sig}")


if __name__ == "__main__":
    main()
