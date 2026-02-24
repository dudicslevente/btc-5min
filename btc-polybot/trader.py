"""Trading simulator for paper trading - BTC 5-minute markets"""
import csv
import json
import logging
from abc import ABC, abstractmethod
from datetime import datetime
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import List, Optional

logger = logging.getLogger(__name__)


@dataclass
class Trade:
    """Represents a single trade"""
    trade_id: str
    timestamp: str
    market_id: str
    market_question: str
    outcome: str          # "Up" or "Down"
    amount: float
    odds: float
    expected_value: float
    status: str = "OPEN"  # OPEN, WON, LOST
    result_amount: float = 0.0
    # BTC-specific metadata
    btc_price_at_bet: float = 0.0
    momentum_score: float = 0.0
    confidence: float = 0.0
    event_slug: str = ""  # For re-fetching from Polymarket API

    def to_dict(self):
        return asdict(self)


class TraderInterface(ABC):
    """Abstract interface that both TradingSimulator and LiveTrader implement."""
    balance: float  # Current balance in USDC (attribute or property)

    @abstractmethod
    def place_trade(self, market_id, market_question, outcome, amount, odds,
                    btc_price=0.0, momentum=0.0, confidence=0.0,
                    event_slug="") -> Optional[Trade]:
        """Place a trade. Returns Trade object or None on failure."""
        pass

    @abstractmethod
    def resolve_trade(self, trade_id: str, won: bool) -> Optional[Trade]:
        """Resolve a trade. Returns updated Trade object."""
        pass

    @abstractmethod
    def get_open_trades(self) -> List[Trade]:
        """Get list of open (unresolved) trades."""
        pass

    @abstractmethod
    def get_portfolio_stats(self) -> dict:
        """Get portfolio statistics."""
        pass


class TradingSimulator(TraderInterface):
    """Simulates trading without actually hitting the Polymarket API"""

    def __init__(self, initial_balance: float = 100.0):
        self.balance = initial_balance
        self.initial_balance = initial_balance
        self.trades: List[Trade] = []
        self.trades_file = Path(__file__).parent / "trading_history.json"
        self._load_history()

    def _load_history(self):
        if self.trades_file.exists():
            try:
                with open(self.trades_file, 'r') as f:
                    data = json.load(f)
                    self.balance = data.get("balance", self.initial_balance)
                    self.trades = [Trade(**t) for t in data.get("trades", [])]
                logger.info(f"Loaded {len(self.trades)} trades from history")
            except Exception as e:
                logger.warning(f"Could not load trading history: {e}")

    def _save_history(self):
        try:
            data = {
                "balance": self.balance,
                "initial_balance": self.initial_balance,
                "trades": [t.to_dict() for t in self.trades]
            }
            with open(self.trades_file, 'w') as f:
                json.dump(data, f, indent=2)
        except Exception as e:
            logger.error(f"Failed to save trading history: {e}")
        self._save_csv()

    def _save_csv(self):
        csv_file = self.trades_file.with_name("trading_results.csv")
        try:
            with open(csv_file, 'w', newline='', encoding='utf-8') as f:
                writer = csv.writer(f)
                writer.writerow([
                    "Trade ID", "Timestamp", "Market", "Outcome",
                    "Amount ($)", "Odds", "Potential Win ($)",
                    "Status", "Payout ($)", "Profit/Loss ($)",
                    "BTC Price", "Momentum", "Confidence"
                ])
                for t in self.trades:
                    if t.status == "WON":
                        pnl = t.result_amount - t.amount
                    elif t.status == "LOST":
                        pnl = -t.amount
                    else:
                        pnl = 0.0
                    writer.writerow([
                        t.trade_id, t.timestamp, t.market_question, t.outcome,
                        f"{t.amount:.2f}", f"{t.odds:.4f}", f"{t.expected_value:.2f}",
                        t.status,
                        f"{t.result_amount:.2f}" if t.status == "WON" else "0.00",
                        f"{pnl:.2f}",
                        f"{t.btc_price_at_bet:.2f}", f"{t.momentum_score:.4f}",
                        f"{t.confidence:.2f}",
                    ])
                # Summary
                writer.writerow([])
                writer.writerow(["SUMMARY"])
                writer.writerow(["Initial Balance", f"${self.initial_balance:.2f}"])
                writer.writerow(["Current Balance", f"${self.balance:.2f}"])
                writer.writerow(["Total P/L", f"${self.balance - self.initial_balance:.2f}"])
                writer.writerow(["Total Trades", len(self.trades)])
                won = len([t for t in self.trades if t.status == "WON"])
                lost = len([t for t in self.trades if t.status == "LOST"])
                open_count = len([t for t in self.trades if t.status == "OPEN"])
                writer.writerow(["Won", won])
                writer.writerow(["Lost", lost])
                writer.writerow(["Open", open_count])
                if won + lost > 0:
                    writer.writerow(["Win Rate", f"{won / (won + lost) * 100:.1f}%"])
                won_trades = [t for t in self.trades if t.status == "WON"]
                if won_trades:
                    biggest = max(won_trades, key=lambda t: t.result_amount - t.amount)
                    writer.writerow(["Biggest Win", f"${biggest.result_amount - biggest.amount:.2f}", biggest.market_question])
                # Consecutive streaks
                resolved = [t for t in self.trades if t.status in ("WON", "LOST")]
                max_cw = cw = 0
                max_cl = cl = 0
                for t in resolved:
                    if t.status == "WON":
                        cw += 1; cl = 0
                    else:
                        cl += 1; cw = 0
                    max_cw = max(max_cw, cw)
                    max_cl = max(max_cl, cl)
                writer.writerow(["Most Consecutive Wins", max_cw])
                writer.writerow(["Most Consecutive Losses", max_cl])
            logger.info(f"CSV saved to {csv_file}")
        except Exception as e:
            logger.error(f"Failed to save CSV: {e}")

    def place_trade(self, market_id, market_question, outcome, amount, odds,
                    btc_price=0.0, momentum=0.0, confidence=0.0,
                    event_slug="") -> Optional[Trade]:
        if amount > self.balance:
            logger.warning(f"Insufficient balance: {self.balance:.2f} < {amount:.2f}")
            return None

        trade_id = f"BTC-{len(self.trades) + 1:05d}"
        trade = Trade(
            trade_id=trade_id,
            timestamp=datetime.now().isoformat(),
            market_id=market_id,
            market_question=market_question,
            outcome=outcome,
            amount=amount,
            odds=odds,
            expected_value=amount * odds,
            btc_price_at_bet=btc_price,
            momentum_score=momentum,
            confidence=confidence,
            event_slug=event_slug,
        )
        self.balance -= amount
        self.trades.append(trade)
        self._save_history()
        logger.info(f"Trade placed: {trade_id} - {outcome} @ {odds:.4f}")
        return trade

    def resolve_trade(self, trade_id: str, won: bool) -> Optional[Trade]:
        trade = None
        for t in self.trades:
            if t.trade_id == trade_id:
                trade = t
                break
        if not trade:
            return None
        if trade.status != "OPEN":
            return trade

        if won:
            trade.status = "WON"
            trade.result_amount = trade.expected_value
            self.balance += trade.result_amount
        else:
            trade.status = "LOST"
            trade.result_amount = 0.0

        self._save_history()
        return trade

    def get_open_trades(self) -> List[Trade]:
        return [t for t in self.trades if t.status == "OPEN"]

    def get_portfolio_stats(self):
        won = len([t for t in self.trades if t.status == "WON"])
        lost = len([t for t in self.trades if t.status == "LOST"])
        open_count = len([t for t in self.trades if t.status == "OPEN"])
        total_pnl = self.balance - self.initial_balance
        return {
            "total_trades": len(self.trades),
            "won_trades": won,
            "lost_trades": lost,
            "open_trades": open_count,
            "win_rate": won / (won + lost) if (won + lost) > 0 else 0,
            "initial_balance": self.initial_balance,
            "current_balance": self.balance,
            "total_profit_loss": total_pnl,
        }
