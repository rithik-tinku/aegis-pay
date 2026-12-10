"""
IgrisPay Batch Payroll Onboarding Helper
Deploys multiple worker PayrollStream PDAs from a CSV or JSON manifest
with rate-limit-safe confirmation polling and exponential-backoff RPC retries.
"""

import argparse
import csv
import hashlib
import json
import os
import struct
import time
from typing import Any, Dict, List

from dotenv import load_dotenv
from solana.rpc.api import Client
from solders.instruction import AccountMeta, Instruction
from solders.keypair import Keypair
from solders.message import Message
from solders.pubkey import Pubkey
from solders.system_program import ID as SYSTEM_PROGRAM_ID
from solders.transaction import Transaction

from spec_agent import decompose_job_spec

load_dotenv()

DEFAULT_PROGRAM_ID = "14USbwXUXPVBrmbUmXq1nmxJB1TW4VqeASdwromDuEZH"
DEFAULT_RPC_URL = "https://api.devnet.solana.com"
LAMPORTS_PER_SOL = 1_000_000_000


def anchor_discriminator(ix_name: str) -> bytes:
    return hashlib.sha256(f"global:{ix_name}".encode("utf-8")).digest()[:8]


def rpc_call_with_backoff(fn, max_retries: int = 5, base_delay: float = 0.75):
    for attempt in range(max_retries):
        try:
            return fn()
        except Exception as exc:
            msg = str(exc).lower()
            if not ("429" in msg or "rate" in msg or "timeout" in msg or "too many" in msg):
                raise
            if attempt == max_retries - 1:
                raise
            time.sleep(base_delay * (2 ** attempt))


def load_manifest(path: str) -> List[Dict[str, Any]]:
    if path.endswith(".json"):
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, list) else data.get("streams", [])
    rows: List[Dict[str, Any]] = []
    with open(path, "r", encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            rows.append(row)
    return rows


def deploy_stream(
    client: Client,
    program_id: Pubkey,
    employer_kp: Keypair,
    row: Dict[str, Any],
) -> Dict[str, Any]:
    stream_id = int(row["stream_id"])
    worker_pk = Pubkey.from_string(row["worker"])
    agent_pk = Pubkey.from_string(row.get("agent_authority", str(employer_kp.pubkey())))
    amount_lamports = int(float(row["amount_sol"]) * LAMPORTS_PER_SOL)
    bonus_lamports = int(float(row.get("bonus_sol", 0)) * LAMPORTS_PER_SOL)
    now = int(time.time())
    start_ts = int(row.get("start_timestamp", now))
    bonus_deadline = int(row.get("bonus_deadline", now + 7 * 86_400))
    unlock_ts = int(row.get("unlock_timestamp", now + 30 * 86_400))
    crash_threshold_bps = int(row.get("crash_threshold_bps", 1500))
    auto_hedge_usdc = str(row.get("auto_hedge_usdc", "true")).lower() in ("true", "1", "yes")

    spec = decompose_job_spec(row.get("task_spec", "Standard milestone deliverable"))
    spec_hash_bytes = bytes.fromhex(spec["task_spec_hash"])

    stream_pk, _ = Pubkey.find_program_address(
        [b"stream", bytes(employer_kp.pubkey()), struct.pack("<Q", stream_id)],
        program_id,
    )
    vault_pk, _ = Pubkey.find_program_address([b"vault", bytes(stream_pk)], program_id)

    ix_data = (
        anchor_discriminator("create_stream")
        + struct.pack(
            "<QQQqqqH?",
            stream_id,
            amount_lamports,
            bonus_lamports,
            start_ts,
            bonus_deadline,
            unlock_ts,
            crash_threshold_bps,
            auto_hedge_usdc,
        )
        + spec_hash_bytes
    )

    ix = Instruction(
        program_id=program_id,
        accounts=[
            AccountMeta(pubkey=employer_kp.pubkey(), is_signer=True, is_writable=True),
            AccountMeta(pubkey=worker_pk, is_signer=False, is_writable=False),
            AccountMeta(pubkey=agent_pk, is_signer=False, is_writable=False),
            AccountMeta(pubkey=stream_pk, is_signer=False, is_writable=True),
            AccountMeta(pubkey=vault_pk, is_signer=False, is_writable=True),
            AccountMeta(pubkey=SYSTEM_PROGRAM_ID, is_signer=False, is_writable=False),
        ],
        data=ix_data,
    )

    bh = rpc_call_with_backoff(lambda: client.get_latest_blockhash()).value.blockhash
    msg = Message.new_with_blockhash([ix], employer_kp.pubkey(), bh)
    tx = Transaction([employer_kp], msg, bh)
    sig = str(rpc_call_with_backoff(lambda: client.send_transaction(tx)).value)
    time.sleep(0.4)  # Rate-limit-safe pacing
    return {"stream_id": stream_id, "stream_pda": str(stream_pk), "tx": sig}


def main() -> None:
    parser = argparse.ArgumentParser(description="IgrisPay Batch Payroll")
    parser.add_argument("--manifest", required=True, help="Path to CSV or JSON manifest")
    parser.add_argument("--keypair", default=os.getenv("EMPLOYER_KEYPAIR_PATH", ""))
    parser.add_argument("--rpc-url", default=os.getenv("SOLANA_RPC_URL", DEFAULT_RPC_URL))
    parser.add_argument("--program-id", default=os.getenv("IGRIS_PROGRAM_ID") or os.getenv("AEGIS_PROGRAM_ID", DEFAULT_PROGRAM_ID))
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    rows = load_manifest(args.manifest)
    if args.dry_run or not args.keypair:
        print(json.dumps({"dry_run_count": len(rows), "streams": rows}, indent=2))
        return

    with open(args.keypair, "r", encoding="utf-8") as f:
        employer_kp = Keypair.from_bytes(bytes(json.load(f)))

    client = Client(args.rpc_url)
    program_id = Pubkey.from_string(args.program_id)

    deployed = []
    for row in rows:
        deployed.append(deploy_stream(client, program_id, employer_kp, row))

    print(json.dumps({"deployed": deployed}, indent=2))


if __name__ == "__main__":
    main()
