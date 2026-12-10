import hashlib, json, os, re, struct, time
from dotenv import load_dotenv
from solana.rpc.api import Client
from solana.rpc.commitment import Confirmed
from solders.instruction import AccountMeta, Instruction
from solders.keypair import Keypair
from solders.pubkey import Pubkey
from solders.system_program import ID as SYSTEM_PROGRAM_ID
from solders.transaction import Transaction


def main() -> None:
    load_dotenv()
    rpc_url = os.getenv("SOLANA_RPC_URL", "https://solana.com")
    program_id = Pubkey.from_string(os.getenv("IGRIS_PROGRAM_ID") or os.getenv("AEGIS_PROGRAM_ID"))
    keypair_path = os.path.expanduser(os.getenv("AGENT_KEYPAIR_PATH", "~/.config/solana/id.json"))

    with open(keypair_path, "r", encoding="utf-8") as f:
        employer = Keypair.from_bytes(bytes(json.load(f)))

    worker = Keypair()
    now = int(time.time())
    stream_id = now
    amount_lamports = 60_000_000          # 0.06 SOL total
    start_timestamp = now - (15 * 86400)  # Started 15 days ago
    unlock_timestamp = now + (15 * 86400) # Unlocks in 15 days (50% vested)
    crash_threshold_bps = int(os.getenv("CRASH_THRESHOLD_BPS", "800"))

    stream_pda, _ = Pubkey.find_program_address(
        [b"stream", bytes(employer.pubkey()), bytes(worker.pubkey()), struct.pack("<Q", stream_id)],
        program_id,
    )
    vault_pda, _ = Pubkey.find_program_address([b"vault", bytes(stream_pda)], program_id)

    disc = hashlib.sha256(b"global:create_stream").digest()[:8]
    data = disc + struct.pack("<QQqqH", stream_id, amount_lamports, start_timestamp, unlock_timestamp, crash_threshold_bps)

    ix = Instruction(
        program_id=program_id,
        data=data,
        accounts=[
            AccountMeta(employer.pubkey(), is_signer=True, is_writable=True),
            AccountMeta(worker.pubkey(), is_signer=False, is_writable=False),
            AccountMeta(employer.pubkey(), is_signer=False, is_writable=False),
            AccountMeta(stream_pda, is_signer=False, is_writable=True),
            AccountMeta(vault_pda, is_signer=False, is_writable=True),
            AccountMeta(SYSTEM_PROGRAM_ID, is_signer=False, is_writable=False),
        ],
    )

    client = Client(rpc_url)
    bh = client.get_latest_blockhash().value.blockhash
    tx = Transaction.new_signed_with_payer([ix], employer.pubkey(), [employer], bh)
    sig = client.send_transaction(tx).value
    client.confirm_transaction(sig, commitment=Confirmed)

    if os.path.exists(".env"):
        with open(".env", "r", encoding="utf-8") as f:
            txt = f.read()
        txt = re.sub(r"^STREAM_PUBKEY=.*$", f"STREAM_PUBKEY={stream_pda}", txt, flags=re.M)
        txt = re.sub(r"^WORKER_PUBKEY=.*$", f"WORKER_PUBKEY={worker.pubkey()}", txt, flags=re.M)
        with open(".env", "w", encoding="utf-8") as f:
            f.write(txt)

    print(json.dumps({
        "stream_pubkey": str(stream_pda),
        "worker_pubkey": str(worker.pubkey()),
        "vault_pubkey": str(vault_pda),
        "amount_sol": amount_lamports / 1e9,
        "vested_pct": 50.0,
        "explorer_url": f"https://explorer.solana.com/tx/{sig}?cluster=devnet",
    }, indent=2))


if __name__ == "__main__":
    main()
