#!/usr/bin/env python3
"""
Manual script to claim Polymarket winnings for the BTC 5-Min bot.
Run this script to forcefully check your trading history and redeem any
unclaimed winning positions on-chain.
"""

import sys
import logging
import yaml
from pathlib import Path

# Setup logging
logging.basicConfig(
    format="%(asctime)s %(levelname)s %(message)s",
    level=logging.INFO,
    handlers=[logging.StreamHandler(sys.stdout)]
)
log = logging.getLogger("claim_winnings")

try:
    from wallet import WalletManager
    from live_trader import LiveTrader
except ImportError:
    log.error("Failed to import live trading modules. Are dependencies installed?")
    log.error("Run: pip install py-clob-client python-dotenv web3")
    sys.exit(1)

def main():
    config_path = Path("config.yaml")
    if not config_path.exists():
        log.error("config.yaml not found in current directory.")
        sys.exit(1)

    with open(config_path, "r") as f:
        cfg = yaml.safe_load(f)

    wallet_cfg = cfg.get("wallet", {})
    chain_id = wallet_cfg.get("chain_id", 137)
    clob_host = wallet_cfg.get("clob_host", "https://clob.polymarket.com")
    usdc_address = wallet_cfg.get("usdc_address", "0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174")
    ctf_exchange = wallet_cfg.get("ctf_exchange_address", "0x4bFb41d5B3570DeFd03C39a9A4D8dE6Bd8B8982E")

    try:
        log.info("Initializing wallet...")
        wallet = WalletManager(
            chain_id=chain_id,
            clob_host=clob_host,
            usdc_address=usdc_address
        )

        if not wallet.test_connection():
            log.error("Wallet connection failed. Check your POLYMARKET_PRIVATE_KEY in .env")
            sys.exit(1)

        bal = wallet.get_balance()
        log.info(f"Current USDC Balance: ${bal:.2f}")

        log.info("Loading live trader history...")
        trader = LiveTrader(wallet_manager=wallet)

        unredeemed = [t for t in trader.trades if t.status == "WON" and not t.tx_hash]
        if not unredeemed:
            log.info("No unclaimed winning trades found in trading_history_live.json!")
            log.info("You're all caught up.")
            return

        log.info(f"Found {len(unredeemed)} unclaimed winning trade(s). Attempting redemption...")
        trader.auto_redeem_all(ctf_exchange, usdc_address)
        
        new_bal = wallet.get_balance()
        log.info(f"Done! New USDC Balance: ${new_bal:.2f} (Recovered ${new_bal - bal:.2f})")

    except Exception as e:
        log.error(f"Error during redemption: {e}", exc_info=True)
        sys.exit(1)

if __name__ == "__main__":
    main()
