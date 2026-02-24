"""
Live trader for real USDC trades on Polymarket via the CLOB API.

Replaces TradingSimulator when trading.mode = "live".
Provides the same interface that btc_bot.py expects:
  - .balance, .trades
  - .place_trade(), .resolve_trade()
  - .get_open_trades(), .get_portfolio_stats()
  - .cancel_order()
  - .auto_redeem_all()
"""
import csv
import json
import logging
import time
from dataclasses import dataclass, asdict
from datetime import datetime
from pathlib import Path
from typing import List, Optional, Dict

logger = logging.getLogger(__name__)


# ─── Data class ───────────────────────────────────────────────────────────

@dataclass
class LiveTrade:
    """Represents a single live on-chain trade."""
    trade_id: str
    timestamp: str
    market_id: str              # conditionId
    market_question: str
    outcome: str                # "Up" or "Down"
    amount: float               # USDC risked
    odds: float
    expected_value: float       # amount * odds
    status: str = "PENDING"     # PENDING → FILLED → WON / LOST / CANCELLED
    result_amount: float = 0.0
    # Live-specific fields
    token_id: str = ""          # CLOB token for the outcome
    order_id: str = ""          # CLOB order ID
    fill_price: float = 0.0     # Actual avg fill price
    fill_size: float = 0.0      # Shares received
    tx_hash: str = ""           # Redemption tx hash
    gas_cost: float = 0.0       # MATIC spent on gas
    # BTC metadata (same as paper)
    btc_price_at_bet: float = 0.0
    momentum_score: float = 0.0
    confidence: float = 0.0
    event_slug: str = ""

    def to_dict(self):
        return asdict(self)


# ─── LiveTrader ───────────────────────────────────────────────────────────

class LiveTrader:
    """Executes real USDC trades via the Polymarket CLOB."""

    def __init__(self, wallet_manager, cfg: dict = None):
        """
        Args:
            wallet_manager: A WalletManager instance (from wallet.py).
            cfg:            Full config dict (from config.yaml). Used to read
                            safety settings such as order_timeout_seconds.
        """
        self.wallet = wallet_manager
        self._cfg = cfg or {}
        self._clob = None           # lazy

        # Persistence
        self.trades_file = Path(__file__).parent / "trading_history_live.json"
        self.trades: List[LiveTrade] = []
        self._load_history()

        # Cache balance
        self._balance_cache: Optional[float] = None
        self._balance_ts: float = 0

    # ── Balance (matches TradingSimulator.balance) ──────────────────────

    @property
    def balance(self) -> float:
        now = time.time()
        if self._balance_cache is None or (now - self._balance_ts) > 30:
            try:
                self._balance_cache = self.wallet.get_balance()
                self._balance_ts = now
            except Exception as e:
                logger.warning(f"Balance query failed: {e}")
                if self._balance_cache is None:
                    self._balance_cache = 0.0
        return self._balance_cache

    def _invalidate_balance(self):
        self._balance_cache = None

    # ── CLOB ────────────────────────────────────────────────────────────

    def _clob_client(self):
        if self._clob is None:
            self._clob = self.wallet.get_clob_client()
        return self._clob

    # ── Token-ID extraction helper ──────────────────────────────────────

    @staticmethod
    def _extract_token_id(market: dict, outcome: str) -> str:
        """Get the CLOB token ID for a given outcome from a Gamma market dict."""
        outcomes_raw = market.get("outcomes", "[]")
        tokens_raw = market.get("clobTokenIds", "[]")
        try:
            outcomes = json.loads(outcomes_raw) if isinstance(outcomes_raw, str) else outcomes_raw
            tokens = json.loads(tokens_raw) if isinstance(tokens_raw, str) else tokens_raw
            mapping = {o: t for o, t in zip(outcomes, tokens) if t}
            return mapping.get(outcome, "")
        except (json.JSONDecodeError, ValueError):
            return ""

    # ── Trade placement ─────────────────────────────────────────────────

    def place_trade(
        self,
        market_id: str,
        market_question: str,
        outcome: str,
        amount: float,
        odds: float,
        btc_price: float = 0.0,
        momentum: float = 0.0,
        confidence: float = 0.0,
        event_slug: str = "",
        market: Optional[dict] = None,
        expected_price: float = 0.0,
    ) -> Optional[LiveTrade]:
        """Place a real BUY limit order on the CLOB.

        Extra kwargs vs TradingSimulator:
            market:         Full Gamma market dict (used to extract token ID).
            expected_price: The ask price we analysed (for slippage tracking).
        """
        if amount > self.balance:
            logger.warning(f"Insufficient balance: ${self.balance:.2f} < ${amount:.2f}")
            return None

        # Resolve token ID
        token_id = ""
        if market:
            token_id = self._extract_token_id(market, outcome)
        if not token_id:
            logger.error(f"No token_id for outcome '{outcome}' — cannot place CLOB order")
            return None

        price = round(1.0 / odds, 4)   # expected price per share

        # Bump price above ask to aggressively cross the spread.
        # +0.05 (5 cents) gives much better fill rates than +0.03 on near-50/50 markets
        # where the ask sits at ~0.50–0.52 and the book moves fast.
        limit_price = round(price + 0.05, 2)
        limit_price = min(limit_price, 0.99)  # never pay more than 99 cents

        # We size based on the limit price so we don't overspend the fixed $ amount.
        # Polymarket strictly requires Maker Amount (USDC = size * price) to have max 2 decimals.
        # Since limit_price has 2 decimals, enforcing size as an integer guarantees this constraint.
        size = int(amount / limit_price)

        # ── Minimum maker amount guard ──────────────────────────────────
        # Polymarket enforces a minimum maker amount of $5.00 (size * price >= 5.00).
        # If integer truncation pushes us below this, bump size by 1 share.
        # The extra cost is at most limit_price (~$0.55 worst case) which is acceptable.
        POLY_MIN_MAKER = 5.0
        while size > 0 and (size * limit_price) < POLY_MIN_MAKER:
            size += 1

        trade_id = f"LIVE-{len(self.trades) + 1:05d}"

        logger.info(
            f"Placing CLOB order: BUY {size} × {outcome} @ limit ${limit_price:.4f} "
            f"(expected ${price:.4f}, total limit ${amount:.2f})"
        )

        try:
            from py_clob_client.order_builder.constants import BUY
            from py_clob_client.clob_types import OrderArgs, OrderType
            from py_clob_client.exceptions import PolyApiException

            clob = self._clob_client()
            signed_order = clob.create_order(OrderArgs(
                token_id=token_id,
                price=limit_price,
                size=size,
                side=BUY,
            ))
            
            # Strategy: try FOK first for immediate fill on liquid 5-min markets.
            # FOK crosses the spread instantly or fails cleanly with no resting order.
            # If FOK fails (illiquid moment), fall back to GTC so the order sits on the
            # book and waits for a maker — the timeout loop will cancel it if unfilled.
            order_id = ""
            try:
                resp = clob.post_order(signed_order, orderType=OrderType.FOK)
                if resp and resp.get("success"):
                    order_id = resp.get("orderID", resp.get("id", ""))
                    logger.info(f"FOK order filled immediately → {order_id}")
            except PolyApiException as e:
                logger.info(f"FOK not filled ({e}), falling back to GTC…")

            # FOK failed or returned no ID — re-sign and post as GTC
            if not order_id:
                signed_order = clob.create_order(OrderArgs(
                    token_id=token_id,
                    price=limit_price,
                    size=size,
                    side=BUY,
                ))
                try:
                    resp = clob.post_order(signed_order, orderType=OrderType.GTC)
                    if resp and resp.get("success"):
                        order_id = resp.get("orderID", resp.get("id", ""))
                        logger.info(f"GTC order posted → {order_id}")
                except PolyApiException as e:
                    logger.warning(f"GTC Order submission failed (PolyApiException): {e}")
                    return None
            
            if not order_id:
                logger.error(f"Order submission failed or returned no ID.")
                return None

            trade = LiveTrade(
                trade_id=trade_id,
                timestamp=datetime.now().isoformat(),
                market_id=market_id,
                market_question=market_question,
                outcome=outcome,
                amount=amount,
                odds=odds,
                expected_value=amount * odds,
                status="PENDING",
                token_id=token_id,
                order_id=order_id,
                btc_price_at_bet=btc_price,
                momentum_score=momentum,
                confidence=confidence,
                event_slug=event_slug,
            )
            self.trades.append(trade)
            self._save_history()
            self._invalidate_balance()

            # Wait for fill (BTC 5-min markets are liquid, usually instant)
            timeout = self._cfg.get("safety", {}).get("order_timeout_seconds", 60)
            self._wait_for_fill(trade, timeout=timeout)
            return trade

        except Exception as e:
            logger.error(f"Order placement failed: {e}", exc_info=True)
            return None

    def _wait_for_fill(self, trade: LiveTrade, timeout: int = 30):
        """Poll order status until filled, cancelled, or timeout. Uses on-chain USDC as ground truth."""
        clob = self._clob_client()
        deadline = time.time() + timeout

        # Ground truth: record USDC balance before
        initial_balance = self.wallet.get_balance()

        while time.time() < deadline:
            try:
                order = clob.get_order(trade.order_id)
                if order is None:
                    break

                status = ""
                size_matched = 0.0
                original_size = 0.0

                average_price = 0.0
                if isinstance(order, dict):
                    status = order.get("status", "").upper()
                    size_matched = float(order.get("size_matched", 0))
                    original_size = float(order.get("original_size", 0))
                    average_price = float(order.get("average_price", 0))
                elif hasattr(order, "status"):
                    status = (order.status or "").upper()
                    size_matched = float(getattr(order, "size_matched", 0))
                    original_size = float(getattr(order, "original_size", 0))
                    average_price = float(getattr(order, "average_price", 0))

                logger.debug(f"Order poll: status={status}, matched={size_matched}/{original_size}, avg_price={average_price}")

                # Check on-chain balance as the ultimate source of truth
                current_balance = self.wallet.get_balance()
                usdc_spent = initial_balance - current_balance
                onchain_filled = usdc_spent >= (trade.amount * 0.90)

                # Fully matched
                if status == "MATCHED" or (size_matched > 0 and size_matched >= original_size * 0.99) or onchain_filled:
                    trade.status = "FILLED"
                    # On-chain balance is ground truth — if it drained, the full bet was filled
                    if onchain_filled:
                        # Use on-chain balance delta as the authoritative fill amount
                        actual_spent = max(usdc_spent, trade.amount * 0.90)
                        trade.fill_price = average_price if average_price > 0 else (1.0 / trade.odds)
                        trade.fill_size = actual_spent / trade.fill_price
                        if size_matched == 0:
                            logger.warning(f"CLOB reported 0 matched, but on-chain USDC dropped by ${usdc_spent:.2f}! Assuming FILLED.")
                    else:
                        # CLOB match data only — do NOT overwrite trade.amount (USDC already sent)
                        trade.fill_size = size_matched
                        trade.fill_price = average_price if average_price > 0 else (1.0 / trade.odds)
                        # Don't touch trade.amount here; it reflects original USDC committed

                    logger.info(f"Order FILLED: {trade.fill_size:.2f} shares @ ${trade.fill_price:.4f}")
                    self._save_history()
                    return

                # Order is still live on the book — keep waiting
                if status == "LIVE":
                    time.sleep(2)
                    continue

                # Cancelled or market resolved before fill
                if status in ("CANCELLED", "CANCELED", "EXPIRED",
                              "CANCELED_MARKET_RESOLVED"):
                    if size_matched > 0:
                        # Partial fill — record what actually matched, keep original amount as USDC committed
                        trade.status = "FILLED"
                        trade.fill_size = size_matched
                        trade.fill_price = average_price if average_price > 0 else (1.0 / trade.odds)
                        # Recalculate amount to reflect only the portion that was actually filled
                        trade.amount = trade.fill_size * trade.fill_price
                        logger.info(f"Partial fill: {size_matched:.2f} shares @ ${trade.fill_price:.4f} (order {status})")
                    else:
                        trade.status = "CANCELLED"
                        logger.warning(f"Order {status} — no fill")
                    self._save_history()
                    return

            except Exception as e:
                logger.debug(f"Order poll error: {e}")
            time.sleep(2)

        # Timeout — check one last time
        try:
            order = clob.get_order(trade.order_id)
            if isinstance(order, dict):
                size_matched = float(order.get("size_matched", 0))
                status = order.get("status", "").upper()
                average_price = float(order.get("average_price", 0))
                
                current_balance = self.wallet.get_balance()
                usdc_spent = initial_balance - current_balance
                onchain_filled = usdc_spent >= (trade.amount * 0.90)
                
                if size_matched > 0 or onchain_filled:
                    trade.status = "FILLED"
                    trade.fill_price = average_price if average_price > 0 else (1.0 / trade.odds)
                    if onchain_filled:
                        # Use on-chain as ground truth for fill size
                        actual_spent = max(usdc_spent, trade.amount * 0.90)
                        trade.fill_size = actual_spent / trade.fill_price
                    else:
                        trade.fill_size = size_matched
                    logger.info(f"Order filled on final check: {trade.fill_size:.2f} shares @ ${trade.fill_price:.4f}")
                    self._save_history()
                    return
                elif status == "LIVE":
                    # Order is still live and unfilled — we MUST cancel it to free collateral
                    logger.warning(f"Order timeout — still LIVE. Cancelling order {trade.order_id} to protect collateral.")
                    self.cancel_order(trade.order_id)
            else:
                self.cancel_order(trade.order_id)
        except Exception:
            # If we error on final check but it timed out, try cancelling anyway
            logger.warning(f"Order timeout with error — attempting blind cancel of {trade.order_id} to protect collateral.")
            self.cancel_order(trade.order_id)

        # Truly unfilled — mark as cancelled
        if trade.status == "PENDING":
            trade.status = "CANCELLED"
            logger.warning("Order timeout — no fill detected, marking CANCELLED")
            self._save_history()

    # ── Cancel ──────────────────────────────────────────────────────────

    def cancel_order(self, order_id: str) -> bool:
        try:
            self._clob_client().cancel(order_id)
            logger.info(f"Order cancelled: {order_id}")
            return True
        except Exception as e:
            logger.error(f"Cancel failed: {e}")
            return False

    # ── Resolution ──────────────────────────────────────────────────────

    def resolve_trade(self, trade_id: str, won: bool) -> Optional[LiveTrade]:
        """Mark trade WON/LOST (mirrors TradingSimulator interface)."""
        trade = None
        for t in self.trades:
            if t.trade_id == trade_id:
                trade = t
                break
        if not trade:
            return None
        if trade.status not in ("FILLED", "PENDING", "OPEN"):
            return trade

        if won:
            trade.status = "WON"
            # Actual payout is 1 USDC per share won
            trade.result_amount = trade.fill_size if trade.fill_size > 0 else trade.expected_value
            logger.info(f"{trade_id} WON — ${trade.result_amount:.2f}")
        else:
            trade.status = "LOST"
            trade.result_amount = 0.0
            logger.info(f"{trade_id} LOST")

        self._save_history()
        self._invalidate_balance()
        return trade

    # ── Redemption ──────────────────────────────────────────────────────

    def auto_redeem_all(self, ctf_exchange_address: str, usdc_address: str):
        """Attempt to redeem all WON trades that haven't been redeemed yet."""
        unredeemed = [t for t in self.trades if t.status == "WON" and not t.tx_hash]
        if not unredeemed:
            return

        logger.info(f"Auto-redeeming {len(unredeemed)} winning position(s)…")
        for trade in unredeemed:
            self._redeem_position(trade, ctf_exchange_address, usdc_address)
        # Note: each _redeem_position() call saves history in its finally block.

    def _redeem_position(self, trade: LiveTrade, ctf_exchange: str, usdc_address: str):
        """Call redeemPositions on the CTF Exchange contract."""
        try:
            w3 = self.wallet.w3

            redeem_abi = [{
                "inputs": [
                    {"name": "collateralToken", "type": "address"},
                    {"name": "parentCollectionId", "type": "bytes32"},
                    {"name": "conditionId", "type": "bytes32"},
                    {"name": "indexSets", "type": "uint256[]"},
                ],
                "name": "redeemPositions",
                "outputs": [],
                "stateMutability": "nonpayable",
                "type": "function",
            }]

            # The exact Conditional Tokens Framework core contract for Polymarket
            CTF_CORE = "0x4D97DCd97eC945f40cF65F87097ACe5EA0476045"

            ctf = w3.eth.contract(
                address=w3.to_checksum_address(CTF_CORE),
                abi=redeem_abi,
            )

            # Pass both index sets [1, 2] — the CTF contract will only pay out the
            # positions you actually hold, so this is safe regardless of whether
            # "Up" maps to index 0 or index 1 in the specific market's outcome array.
            # Using a hardcoded outcome-name-to-index mapping was fragile because
            # Polymarket does not guarantee a fixed ordering across all markets.
            index_sets = [1, 2]

            condition_id = trade.market_id
            if not condition_id.startswith("0x"):
                condition_id = "0x" + condition_id
            parent = b"\x00" * 32

            tx = ctf.functions.redeemPositions(
                w3.to_checksum_address(usdc_address),
                parent,
                bytes.fromhex(condition_id[2:]),
                index_sets,
            ).build_transaction({
                "from": self.wallet.address,
                "nonce": w3.eth.get_transaction_count(self.wallet.address),
                "gas": 300_000,
                "maxFeePerGas": w3.eth.gas_price * 2,
                "maxPriorityFeePerGas": w3.to_wei(30, "gwei"),
            })

            signed = w3.eth.account.sign_transaction(tx, self.wallet.private_key)
            tx_hash = w3.eth.send_raw_transaction(signed.raw_transaction)
            receipt = w3.eth.wait_for_transaction_receipt(tx_hash, timeout=60)

            trade.tx_hash = tx_hash.hex()
            trade.gas_cost = float(w3.from_wei(
                receipt["gasUsed"] * receipt.get("effectiveGasPrice", 0), "ether"
            ))

            status = "✔" if receipt["status"] == 1 else "✗ FAILED"
            logger.info(f"Redeem {status}: tx={trade.tx_hash[:16]}… gas={trade.gas_cost:.6f} MATIC")
            self._invalidate_balance()

        except Exception as e:
            logger.error(f"Redemption failed for {trade.trade_id}: {e}", exc_info=True)
        finally:
            # Always persist state, even on failure — so the bot can retry on next
            # startup and we don't lose the WON status between sessions.
            self._save_history()

    # ── Portfolio (matches TradingSimulator) ─────────────────────────────

    def get_open_trades(self) -> List[LiveTrade]:
        return [t for t in self.trades if t.status in ("PENDING", "FILLED", "OPEN")]

    def get_portfolio_stats(self) -> dict:
        won = len([t for t in self.trades if t.status == "WON"])
        lost = len([t for t in self.trades if t.status == "LOST"])
        open_count = len(self.get_open_trades())
        current = self.balance
        initial = current  # live mode doesn't track "initial" the same way

        return {
            "total_trades": len(self.trades),
            "won_trades": won,
            "lost_trades": lost,
            "open_trades": open_count,
            "win_rate": won / (won + lost) if (won + lost) > 0 else 0,
            "initial_balance": initial,
            "current_balance": current,
            "total_profit_loss": sum(
                (t.result_amount - t.amount) if t.status == "WON" else
                (-t.amount if t.status == "LOST" else 0.0)
                for t in self.trades
            ),
        }

    # ── Persistence ─────────────────────────────────────────────────────

    def _load_history(self):
        if self.trades_file.exists():
            try:
                with open(self.trades_file, 'r') as f:
                    data = json.load(f)
                    self.trades = [LiveTrade(**t) for t in data.get("trades", [])]
                logger.info(f"Loaded {len(self.trades)} live trade(s)")
            except Exception as e:
                logger.warning(f"Could not load live history: {e}")

    def _save_history(self):
        try:
            with open(self.trades_file, 'w') as f:
                json.dump({"trades": [t.to_dict() for t in self.trades]}, f, indent=2)
        except Exception as e:
            logger.error(f"Save failed: {e}")
        self._save_csv()

    def _save_csv(self):
        csv_path = self.trades_file.with_name("trading_results_live.csv")
        try:
            with open(csv_path, 'w', newline='', encoding='utf-8') as f:
                w = csv.writer(f)
                w.writerow([
                    "Trade ID", "Timestamp", "Market", "Outcome",
                    "Amount ($)", "Odds", "Potential Win ($)",
                    "Status", "Payout ($)", "P/L ($)",
                    "Order ID", "Fill Price", "TX Hash", "Gas (MATIC)",
                    "BTC Price", "Momentum", "Confidence",
                ])
                for t in self.trades:
                    pnl = (t.result_amount - t.amount) if t.status == "WON" else (
                        -t.amount if t.status == "LOST" else 0.0
                    )
                    w.writerow([
                        t.trade_id, t.timestamp, t.market_question, t.outcome,
                        f"{t.amount:.2f}", f"{t.odds:.4f}", f"{t.expected_value:.2f}",
                        t.status,
                        f"{t.result_amount:.2f}" if t.status == "WON" else "0.00",
                        f"{pnl:.2f}",
                        t.order_id[:20] if t.order_id else "",
                        f"{t.fill_price:.4f}" if t.fill_price else "",
                        t.tx_hash[:20] if t.tx_hash else "",
                        f"{t.gas_cost:.6f}" if t.gas_cost else "",
                        f"{t.btc_price_at_bet:.2f}",
                        f"{t.momentum_score:.4f}",
                        f"{t.confidence:.2f}",
                    ])
        except Exception as e:
            logger.error(f"CSV save failed: {e}")
