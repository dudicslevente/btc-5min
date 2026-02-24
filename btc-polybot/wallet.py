"""
Wallet & authentication manager for Polymarket live trading.

Handles:
  - Loading private key from .env
  - Initialising py-clob-client ClobClient (signed order support)
  - Deriving / persisting CLOB API credentials
  - Querying on-chain USDC + MATIC balances on Polygon
"""
import os
import logging
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv, set_key

logger = logging.getLogger(__name__)

# Minimal ERC-20 ABI for balanceOf
_ERC20_BALANCE_ABI = [
    {
        "constant": True,
        "inputs": [{"name": "_owner", "type": "address"}],
        "name": "balanceOf",
        "outputs": [{"name": "balance", "type": "uint256"}],
        "type": "function",
    }
]


class WalletManager:
    """Manages wallet credentials and on-chain queries for live trading."""

    def __init__(
        self,
        chain_id: int = 137,
        clob_host: str = "https://clob.polymarket.com",
        usdc_address: str = "0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174",
    ):
        self.chain_id = chain_id
        self.clob_host = clob_host
        self.usdc_address = usdc_address
        self.usdc_decimals = 6

        # Load .env from project root
        self._env_path = Path(__file__).parent / ".env"
        load_dotenv(self._env_path)

        self._private_key = os.getenv("POLYMARKET_PRIVATE_KEY", "").strip()
        if not self._private_key:
            raise ValueError(
                "POLYMARKET_PRIVATE_KEY not set. "
                "Copy .env.example → .env and add your Polygon wallet private key."
            )

        self._w3 = None       # Lazy
        self._address = None
        self._clob = None     # Lazy

    # ── Web3 / on-chain ─────────────────────────────────────────────────

    @property
    def w3(self):
        """Lazy-init Web3 connection to Polygon."""
        if self._w3 is None:
            from web3 import Web3

            # Try user-specified RPC first, then public fallbacks
            rpc_url = os.getenv("POLYGON_RPC_URL", "").strip()
            rpc_candidates = []
            if rpc_url:
                rpc_candidates.append(rpc_url)
            rpc_candidates.extend([
                "https://polygon-bor-rpc.publicnode.com",
                "https://polygon.drpc.org",
                "https://polygon-rpc.com",
            ])

            for url in rpc_candidates:
                try:
                    w3 = Web3(Web3.HTTPProvider(url, request_kwargs={"timeout": 10}))
                    # Actually fetch a block to verify connectivity
                    # (web3 v7 is_connected() is unreliable with many providers)
                    _ = w3.eth.block_number
                    self._w3 = w3
                    logger.info(f"Connected to Polygon RPC: {url}")
                    break
                except Exception:
                    continue

            if self._w3 is None:
                raise ConnectionError(
                    "Cannot connect to any Polygon RPC. "
                    "Set POLYGON_RPC_URL in your .env file. "
                    "Get a free key at https://www.alchemy.com/ or https://www.infura.io/\n"
                    f"Tried: {rpc_candidates}"
                )

            acct = self._w3.eth.account.from_key(self._private_key)
            self._address = acct.address
            logger.info(f"Wallet address: {self._address}")
        return self._w3

    @property
    def address(self) -> str:
        """Wallet address derived from private key."""
        if self._address is None:
            _ = self.w3  # triggers init
        return self._address

    @property
    def private_key(self) -> str:
        return self._private_key

    # ── Balance queries ─────────────────────────────────────────────────

    def get_balance(self) -> float:
        """Return USDC balance in human-readable USD units."""
        w3 = self.w3
        contract = w3.eth.contract(
            address=w3.to_checksum_address(self.usdc_address),
            abi=_ERC20_BALANCE_ABI,
        )
        raw = contract.functions.balanceOf(self.address).call()
        return raw / (10 ** self.usdc_decimals)

    def get_matic_balance(self) -> float:
        """Return native MATIC balance (needed for gas)."""
        w3 = self.w3
        raw = w3.eth.get_balance(self.address)
        return float(w3.from_wei(raw, "ether"))

    def ensure_usdc_allowance(
        self,
        ctf_exchange: str = "0x4bFb41d5B3570DeFd03C39a9A4D8dE6Bd8B8982E",
        neg_risk_exchange: str = "0xC5d563A36AE78145C45a50134d48A1215220f80a",
    ):
        """Approve the Polymarket exchange contracts to spend USDC if not already approved."""
        w3 = self.w3
        MAX_UINT256 = 2**256 - 1
        APPROVE_ABI = [
            {
                "inputs": [
                    {"name": "spender", "type": "address"},
                    {"name": "amount", "type": "uint256"},
                ],
                "name": "approve",
                "outputs": [{"name": "", "type": "bool"}],
                "type": "function",
            }
        ]
        ALLOWANCE_ABI = [
            {
                "constant": True,
                "inputs": [
                    {"name": "owner", "type": "address"},
                    {"name": "spender", "type": "address"},
                ],
                "name": "allowance",
                "outputs": [{"name": "", "type": "uint256"}],
                "type": "function",
            }
        ]

        usdc = w3.eth.contract(
            address=w3.to_checksum_address(self.usdc_address),
            abi=_ERC20_BALANCE_ABI + APPROVE_ABI + ALLOWANCE_ABI,
        )

        for name, spender in [("CTF Exchange", ctf_exchange), ("NegRisk Exchange", neg_risk_exchange)]:
            spender_cs = w3.to_checksum_address(spender)
            current = usdc.functions.allowance(self.address, spender_cs).call()
            if current >= 10**12:  # already approved for at least $1M
                logger.info(f"USDC allowance for {name}: OK")
                continue

            logger.info(f"Approving USDC for {name}…")
            tx = usdc.functions.approve(spender_cs, MAX_UINT256).build_transaction({
                "from": self.address,
                "nonce": w3.eth.get_transaction_count(self.address),
                "gas": 100_000,
                "maxFeePerGas": w3.eth.gas_price * 2,
                "maxPriorityFeePerGas": w3.to_wei(30, "gwei"),
            })
            signed = w3.eth.account.sign_transaction(tx, self._private_key)
            tx_hash = w3.eth.send_raw_transaction(signed.raw_transaction)
            receipt = w3.eth.wait_for_transaction_receipt(tx_hash, timeout=60)
            status = "✔" if receipt["status"] == 1 else "✗ FAILED"
            logger.info(f"Approve {name} {status}: tx={tx_hash.hex()[:16]}…")

    # ── CLOB client ─────────────────────────────────────────────────────

    def get_clob_client(self):
        """Return an authenticated ClobClient, creating one if needed."""
        if self._clob is not None:
            return self._clob

        from py_clob_client.client import ClobClient

        # Prepare ApiCreds object
        from py_clob_client.clob_types import ApiCreds
        
        api_key = os.getenv("POLYMARKET_API_KEY", "").strip()
        api_secret = os.getenv("POLYMARKET_API_SECRET", "").strip()
        api_passphrase = os.getenv("POLYMARKET_API_PASSPHRASE", "").strip()
        
        creds_obj = None
        
        if api_key and api_secret and api_passphrase:
            logger.info("Using stored CLOB API credentials")
            creds_obj = ApiCreds(
                api_key=api_key,
                api_secret=api_secret,
                api_passphrase=api_passphrase
            )
            self._clob = ClobClient(
                self.clob_host,
                key=self._private_key,
                chain_id=self.chain_id,
                signature_type=0,  # EOA
                creds=creds_obj,
            )
        else:
            logger.info("Creating new CLOB API credentials…")
            client = ClobClient(
                self.clob_host,
                key=self._private_key,
                chain_id=self.chain_id,
                signature_type=0,
            )
            
            # ... (creation logic remains same, produces 'creds' dict) ...
            
            # Try create_api_key first (works for most wallets),
            # fall back to derive_api_key
            creds = None
            try:
                resp = client.create_api_key()
                # create_api_key returns an ApiCreds object
                if hasattr(resp, "api_key"):
                    creds = {
                        "apiKey": resp.api_key,
                        "secret": resp.api_secret,
                        "passphrase": resp.api_passphrase,
                    }
                elif isinstance(resp, dict):
                    creds = resp
                logger.info("CLOB API credentials created ✔")
            except Exception as e1:
                logger.debug(f"create_api_key failed ({e1}), trying derive…")
                try:
                    resp = client.derive_api_key()
                    if hasattr(resp, "api_key"):
                        creds = {
                            "apiKey": resp.api_key,
                            "secret": resp.api_secret,
                            "passphrase": resp.api_passphrase,
                        }
                    elif isinstance(resp, dict):
                        creds = resp
                    else:
                        creds = {
                            "apiKey": str(getattr(resp, "apiKey", getattr(resp, "api_key", ""))),
                            "secret": str(getattr(resp, "secret", getattr(resp, "api_secret", ""))),
                            "passphrase": str(getattr(resp, "passphrase", getattr(resp, "api_passphrase", ""))),
                        }
                    logger.info("CLOB API credentials derived ✔")
                except Exception as e2:
                    raise RuntimeError(
                        f"Could not create or derive CLOB API key. "
                        f"create: {e1} | derive: {e2}\n"
                        f"Make sure your wallet is registered on polymarket.com"
                    )

            # Persist so we don't re-create every run
            set_key(str(self._env_path), "POLYMARKET_API_KEY", creds["apiKey"])
            set_key(str(self._env_path), "POLYMARKET_API_SECRET", creds["secret"])
            set_key(str(self._env_path), "POLYMARKET_API_PASSPHRASE", creds["passphrase"])
            
            # Instantiate ApiCreds object for the client
            creds_obj = ApiCreds(
                api_key=creds["apiKey"],
                api_secret=creds["secret"],
                api_passphrase=creds["passphrase"]
            )

            self._clob = ClobClient(
                self.clob_host,
                key=self._private_key,
                chain_id=self.chain_id,
                signature_type=0,
                creds=creds_obj,
            )

        return self._clob

    # ── Connection test ─────────────────────────────────────────────────

    def test_connection(self) -> bool:
        """Quick sanity check: can we reach Polygon and the CLOB?"""
        try:
            # Check Polygon RPC (accessing .w3 triggers fallback logic)
            w3 = self.w3
            _ = w3.eth.block_number  # actual network call

            # Check CLOB API
            clob = self.get_clob_client()
            clob.get_server_time()

            logger.info("Wallet connection test passed ✔")
            return True

        except Exception as e:
            logger.error(f"Wallet connection test failed: {e}")
            return False
