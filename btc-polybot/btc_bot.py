"""
BTC 5-Minute Up/Down Polymarket Trading Bot

One-at-a-time strategy:
  1. Find the NEXT upcoming 5-minute market
  2. Analyse BTC price with multi-source data & technicals
  3. Bet on it (or skip if filters reject)
  4. Wait for resolution
  5. Repeat

Market structure (from Polymarket):
  - Slug pattern: btc-updown-5m-{unix_timestamp}
  - Outcomes: ["Up", "Down"]
  - Resolves "Up" if BTC price at end >= price at start
  - Markets created ~5-10 minutes ahead
  - Resolution via Chainlink BTC-USD price feed
"""
import json
import logging
import time
import sys
import yaml
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, Dict, List

import requests

from trader import TradingSimulator
from btc_price import BTCPriceClient, TechnicalSignal

# ─── Logging ────────────────────────────────────────────────────────────

def setup_logging(cfg: dict):
    level = getattr(logging, cfg.get("runtime", {}).get("log_level", "INFO"))
    log_file = cfg.get("runtime", {}).get("log_file", "btc-bot.log")
    fmt = "%(asctime)s %(message)s"
    logging.basicConfig(format=fmt, level=level,
                        handlers=[
                            logging.StreamHandler(sys.stdout),
                            logging.FileHandler(log_file, encoding="utf-8"),
                        ])

log = logging.getLogger("btc_bot")


def p(msg: str = ""):
    """Print directly to terminal (no timestamp prefix) for dashboard output."""
    print(msg, flush=True)


# ─── Polymarket client ──────────────────────────────────────────────────

class PolymarketClient:
    """Finds and reads BTC 5-minute up/down markets."""

    GAMMA_HOST = "https://gamma-api.polymarket.com"

    def __init__(self, session: Optional[requests.Session] = None):
        self.session = session or requests.Session()

    def find_next_market(self) -> Optional[dict]:
        """
        Find the NEXT upcoming BTC 5-minute market whose 5-min window
        hasn't ended yet. Skips already-resolved and already-ended markets.
        """
        now = int(time.time())
        base = now - (now % 300)

        # Check current slot and the next few
        for offset in range(0, 6):
            ts = base + offset * 300
            end_ts = ts + 300
            # Skip markets whose window has already ended
            if end_ts <= now:
                continue
            slug = f"btc-updown-5m-{ts}"
            event = self._fetch_event_by_slug(slug)
            if not event:
                continue
            for market in event.get("markets", []):
                if self.is_resolved(market):
                    continue
                if market.get("active") is False:
                    continue
                market["_event_slug"] = slug
                market["_event_title"] = event.get("title", "")
                market["_event_start_ts"] = ts
                market["_event_end_ts"] = end_ts
                return market
        return None

    def find_all_markets(self, lookahead_minutes: int = 15) -> List[dict]:
        """Find all BTC 5-min markets (for display/resolution)."""
        now = int(time.time())
        base = now - (now % 300)
        markets = []
        for offset in range(-2, lookahead_minutes // 5 + 3):
            ts = base + offset * 300
            slug = f"btc-updown-5m-{ts}"
            event = self._fetch_event_by_slug(slug)
            if event:
                for market in event.get("markets", []):
                    market["_event_slug"] = slug
                    market["_event_title"] = event.get("title", "")
                    market["_event_start_ts"] = ts
                    market["_event_end_ts"] = ts + 300
                    markets.append(market)
        return markets

    def _fetch_event_by_slug(self, slug: str) -> Optional[dict]:
        """Fetch a single event by slug. Returns None if not found."""
        try:
            resp = self.session.get(
                f"{self.GAMMA_HOST}/events",
                params={"slug": slug},
                timeout=10,
            )
            resp.raise_for_status()
            data = resp.json()
            if isinstance(data, list) and len(data) > 0:
                return data[0]
            return None
        except Exception:
            return None

    def fetch_market_by_id(self, condition_id: str) -> Optional[dict]:
        """Fetch a single market's current state."""
        try:
            resp = self.session.get(
                f"{self.GAMMA_HOST}/markets/{condition_id}",
                timeout=10,
            )
            resp.raise_for_status()
            return resp.json()
        except Exception:
            return None

    @staticmethod
    def parse_market_prices(market: dict) -> Dict[str, float]:
        """
        Parse outcomePrices from the Polymarket API.
        Returns: {"Up": 0.52, "Down": 0.48} or similar.
        """
        outcomes_raw = market.get("outcomes", "[]")
        prices_raw = market.get("outcomePrices", "[]")
        try:
            outcomes = json.loads(outcomes_raw) if isinstance(outcomes_raw, str) else outcomes_raw
            prices = json.loads(prices_raw) if isinstance(prices_raw, str) else prices_raw
            return {o: float(p) for o, p in zip(outcomes, prices)}
        except (json.JSONDecodeError, ValueError):
            return {}

    @staticmethod
    def extract_winner(market: dict) -> Optional[str]:
        """
        Determine the winner of a resolved market.
        Winner is the outcome whose price is >= 0.95.
        (Polymarket prices converge to 1.0 over ~5-10 minutes after end)
        """
        prices = PolymarketClient.parse_market_prices(market)
        for outcome, price in prices.items():
            if price >= 0.95:
                return outcome
        return None

    @staticmethod
    def is_resolved(market: dict) -> bool:
        """Check if a market has resolved.
        Uses multiple signals: closed flag, resolved flag, acceptingOrders=False,
        or price convergence (one outcome >= 0.95).
        """
        if market.get("closed", False) or market.get("resolved", False):
            return True
        if market.get("acceptingOrders") is False:
            return True
        # Check price convergence (prices approach 1.0 before closed flag flips)
        prices = PolymarketClient.parse_market_prices(market)
        for price in prices.values():
            if price >= 0.95:
                return True
        return False


# ─── Main bot logic ─────────────────────────────────────────────────────

class BTCBot:
    """Main trading bot for BTC 5-minute markets. One bet at a time."""

    def __init__(self, config_path: str = "config.yaml"):
        # Resolve config relative to script directory
        script_dir = Path(__file__).parent
        config_file = Path(config_path)
        if not config_file.is_absolute():
            config_file = script_dir / config_file
        with open(config_file, 'r') as f:
            self.cfg = yaml.safe_load(f)

        setup_logging(self.cfg)

        strategy = self.cfg.get("strategy", {})
        self.min_confidence = strategy.get("min_confidence", 0.60)
        self.bet_amount = strategy.get("bet_amount", 0.10)
        self.max_spend = strategy.get("max_spend", 10.0)
        self.min_odds = strategy.get("min_odds", 1.3)
        self.max_odds = strategy.get("max_odds", 5.0)

        # New edge-based strategy settings (inspired by reference bot)
        self.bias_threshold = strategy.get("bias_threshold", 0.08)
        self.strong_bias_threshold = strategy.get("strong_bias_threshold", 0.15)
        self.lookback_minutes = strategy.get("lookback_minutes", 3)
        self.min_edge = strategy.get("min_edge", 0.02)       # 2% minimum edge
        self.max_buy_price = strategy.get("max_buy_price", 0.57)  # Never pay > 57 cents
        self.est_fee_pct = strategy.get("est_fee_pct", 0.015)  # 1.5% estimated fees+slippage

        # Safety settings
        safety = self.cfg.get("safety", {})
        self.daily_loss_limit_pct = safety.get("daily_loss_limit_pct", 0.20)
        self.max_consecutive_losses = safety.get("max_consecutive_losses", 5)
        self.loss_cooldown_seconds = safety.get("loss_cooldown_seconds", 600)

        self.poly = PolymarketClient()
        self.price_client = BTCPriceClient()
        self.trader = TradingSimulator(initial_balance=100.0)

        self._bet_markets: set = set()
        for t in self.trader.trades:
            self._bet_markets.add(t.market_id)

        # Safety tracking state
        self._session_start_balance = self.trader.balance
        self._consecutive_losses = 0
        self._loss_cooldown_until = 0
        self._daily_trades = 0
        self._markets_skipped = 0   # Track how many we skip (for stats)

    def run(self):
        """Main loop: find next market → analyse → edge check → bet → wait → resolve → repeat."""
        self._print_banner()
        cycle = 0

        while True:
            cycle += 1
            try:
                # ── Step 1: Resolve any leftover open trades ──
                self._resolve_open_trades()

                # ── Safety check: daily loss limit ──
                daily_pnl = self.trader.balance - self._session_start_balance
                daily_pnl_pct = daily_pnl / self._session_start_balance if self._session_start_balance > 0 else 0
                if daily_pnl_pct <= -self.daily_loss_limit_pct:
                    p(f"\n  ⛔ DAILY LOSS LIMIT HIT: {daily_pnl_pct:.1%} (limit: -{self.daily_loss_limit_pct:.0%})")
                    p(f"     Session P/L: ${daily_pnl:+.2f}. Stopping for safety.")
                    break

                # ── Safety check: consecutive loss cooldown ──
                now_ts = int(time.time())
                if now_ts < self._loss_cooldown_until:
                    remaining = self._loss_cooldown_until - now_ts
                    p(f"\n  ⏸  Loss cooldown active. {remaining}s remaining...")
                    time.sleep(min(30, remaining))
                    continue

                # ── Step 2: Find the NEXT upcoming market ──
                p(f"\n{'═' * 60}")
                p(f"  CYCLE {cycle}  |  {datetime.now().strftime('%H:%M:%S')}  |  Looking for next market...")
                p(f"  Balance: ${self.trader.balance:.2f} | Session P/L: ${daily_pnl:+.2f} | Skipped: {self._markets_skipped}")
                p(f"{'═' * 60}")

                market = self.poly.find_next_market()
                if not market:
                    p("  No upcoming market found. Retrying in 15s...")
                    time.sleep(15)
                    continue

                cid = market.get("conditionId") or market.get("id", "")
                question = market.get("question", market.get("_event_title", ""))
                start_ts = market.get("_event_start_ts", 0)
                end_ts = market.get("_event_end_ts", start_ts + 300)
                prices = self.poly.parse_market_prices(market)

                # Already bet on this one?
                if cid in self._bet_markets:
                    p(f"  Already bet on this market. Waiting for it to resolve...")
                    self._wait_and_resolve(cid, end_ts, question)
                    continue

                # Show market info
                now = int(time.time())
                secs_to_start = max(0, start_ts - now)
                secs_to_end = max(0, end_ts - now)

                p(f"\n  NEXT MARKET: {question}")
                p(f"  ├─ Prices:    Up={prices.get('Up', '?'):.3f}  |  Down={prices.get('Down', '?'):.3f}")
                p(f"  ├─ Starts in: {secs_to_start}s  |  Ends in: {secs_to_end}s")
                p(f"  └─ Market ID: {cid[:20]}...")

                # ── Step 3: Run technical analysis ──
                p(f"\n  {'─' * 40}")
                p(f"  ANALYSING BTC...")
                signal = self.price_client.analyze(
                    bias_threshold=self.bias_threshold,
                    strong_threshold=self.strong_bias_threshold,
                    lookback_minutes=self.lookback_minutes,
                )
                if not signal:
                    p("  ✗ Technical analysis failed. Will re-check...")
                    placed = self._recheck_loop(market, cid, question, end_ts)
                else:
                    self._print_signal(signal)

                    # ── Step 4: Evaluate & possibly re-evaluate every 50s ──
                    placed = self._evaluate_and_maybe_bet(
                        signal, market, cid, question, prices, end_ts
                    )

                    if not placed:
                        # Re-check every 50 seconds until market ends
                        placed = self._recheck_loop(market, cid, question, end_ts)

                if placed:
                    # ── Wait for resolution ──
                    self._wait_and_resolve(cid, end_ts, question)
                    self._print_portfolio()
                else:
                    self._markets_skipped += 1
                    # Wait for this market to end before moving on
                    now = int(time.time())
                    remaining = end_ts - now + 5
                    if remaining > 0:
                        p(f"    Market ending in {remaining}s — moving on after.")
                        time.sleep(remaining)

            except KeyboardInterrupt:
                p("\n  Bot stopped by user.")
                break
            except Exception as e:
                log.error(f"Error in cycle {cycle}: {e}", exc_info=True)
                time.sleep(10)

        self._print_final_report()

    def _evaluate_and_maybe_bet(self, signal, market, cid, question, prices, end_ts) -> bool:
        """Run edge analysis + filters on a signal. If passes, place bet. Returns True if bet placed."""
        # Check for flat/no bias
        if signal.direction == "FLAT" or signal.bias_strength == "NONE":
            p(f"\n  ✗ No clear bias (3m: {signal.momentum_3m:+.3f}%, need ±{self.bias_threshold}%)")
            return False

        direction = signal.direction
        # Re-fetch market prices (they may have moved)
        fresh_market = self.poly.find_next_market()
        if fresh_market and (fresh_market.get("conditionId") or fresh_market.get("id", "")) == cid:
            prices = self.poly.parse_market_prices(fresh_market)

        our_price = prices.get(direction, 0.5)
        if our_price <= 0 or our_price >= 1:
            p(f"  ✗ Price out of range ({our_price})")
            return False

        odds = 1.0 / our_price
        fair_prob = signal.fair_probability
        gross_edge = fair_prob - our_price
        net_edge = gross_edge - self.est_fee_pct

        p(f"\n  EDGE ANALYSIS:")
        p(f"  ├─ Fair probability:    {fair_prob:.1%}")
        p(f"  ├─ Market price:        {our_price:.3f} ({our_price*100:.1f}%)")
        p(f"  ├─ Gross edge:          {gross_edge*100:+.2f}%")
        p(f"  ├─ Est. fees/slippage:  {self.est_fee_pct*100:.1f}%")
        p(f"  └─ Net edge:            {net_edge*100:+.2f}%")

        skip_reason = self._check_filters(signal, odds, our_price, fair_prob, net_edge)
        if skip_reason:
            p(f"\n  ✗ SKIP: {skip_reason}")
            return False

        # All filters passed — place bet
        return self._place_bet(signal, market, cid, question, direction, our_price, odds, fair_prob, net_edge)

    def _place_bet(self, signal, market, cid, question, direction, our_price, odds, fair_prob, net_edge) -> bool:
        """Place a bet and return True on success."""
        if self.trader.balance > 10.0:
            bet_amount = round(self.trader.balance * 0.10, 2)
            bet_label = f"${bet_amount:.2f} (10% of ${self.trader.balance:.2f})"
        else:
            bet_amount = 1.00
            bet_label = "$1.00 (balance ≤ $10)"
        ev = fair_prob * odds
        potential_win = bet_amount * odds
        profit_if_win = potential_win - bet_amount

        p(f"\n  {'━' * 40}")
        p(f"  ★ PLACING BET ★")
        p(f"  ├─ Direction:    {direction} ({signal.bias_strength} bias)")
        p(f"  ├─ Amount:       {bet_label}")
        p(f"  ├─ Odds:         {odds:.3f}x ({our_price*100:.1f}¢)")
        p(f"  ├─ Fair prob:    {fair_prob:.1%}")
        p(f"  ├─ Net edge:     {net_edge*100:+.2f}%")
        p(f"  ├─ EV:           {ev:.3f}")
        p(f"  ├─ If win:       +${profit_if_win:.2f}")
        p(f"  └─ If lose:      -${bet_amount:.2f}")

        trade = self.trader.place_trade(
            market_id=cid,
            market_question=question,
            outcome=direction,
            amount=bet_amount,
            odds=odds,
            btc_price=signal.current_price,
            momentum=signal.momentum_3m,
            confidence=signal.confidence,
            event_slug=market.get("_event_slug", ""),
        )
        if trade:
            self._bet_markets.add(cid)
            self._daily_trades += 1
            p(f"  Trade ID: {trade.trade_id}")
            return True
        return False

    def _recheck_loop(self, market, cid, question, end_ts) -> bool:
        """Re-evaluate a skipped market every 50 seconds until it ends.
        If conditions become favorable, place the bet. Returns True if bet placed."""
        recheck = 0
        while True:
            now = int(time.time())
            remaining = end_ts - now
            if remaining < 30:  # Don't bet in last 30 seconds (too risky)
                p(f"    Market ending soon ({remaining}s left) — giving up on this one.")
                return False

            recheck += 1
            p(f"\n    ⏳ Re-checking in 50s... ({remaining}s left in market)")
            time.sleep(50)

            # Fresh analysis
            p(f"\n  RE-EVALUATION #{recheck}")
            signal = self.price_client.analyze(
                bias_threshold=self.bias_threshold,
                strong_threshold=self.strong_bias_threshold,
                lookback_minutes=self.lookback_minutes,
            )
            if not signal:
                p("  ✗ Analysis failed, will try again...")
                continue

            self._print_signal(signal)

            # Re-fetch prices
            prices = self.poly.parse_market_prices(market)

            placed = self._evaluate_and_maybe_bet(signal, market, cid, question, prices, end_ts)
            if placed:
                return True

    def _check_filters(self, signal: TechnicalSignal, odds: float,
                       market_price: float, fair_prob: float, net_edge: float) -> Optional[str]:
        """Check value betting filters. Returns skip reason or None if OK.

        Filters (in order, fail-fast):
        1. Minimum confidence
        2. Market price too high (max buy price)
        3. Must buy BELOW fair value
        4. Minimum net edge (after fees)
        5. Odds within acceptable range
        6. Positive expected value
        """
        # Filter 1: Minimum confidence
        if signal.confidence < self.min_confidence:
            return f"Confidence {signal.confidence:.2f} < {self.min_confidence} minimum"

        # Filter 2: Max buy price - never pay too much for a position
        if market_price > self.max_buy_price:
            return f"Market price too high: {market_price:.3f} > {self.max_buy_price} max (odds only {odds:.2f}x)"

        # Filter 3: Must buy BELOW fair value (edge must be positive)
        if market_price >= fair_prob:
            return (f"No edge: market price {market_price*100:.1f}% >= fair prob {fair_prob*100:.1f}% "
                    f"(need to buy BELOW fair value)")

        # Filter 4: Minimum net edge
        if net_edge < self.min_edge:
            return (f"Edge too small: {net_edge*100:.2f}% net < {self.min_edge*100:.1f}% minimum "
                    f"(gross: {(fair_prob - market_price)*100:.2f}%)")

        # Filter 5: Odds range
        if odds < self.min_odds:
            return f"Odds {odds:.3f}x < {self.min_odds}x minimum"
        if odds > self.max_odds:
            return f"Odds {odds:.3f}x > {self.max_odds}x maximum"

        # Filter 6: Positive expected value
        ev = fair_prob * odds
        if ev <= 1.0:
            return f"Negative EV ({ev:.3f} = {fair_prob:.3f} × {odds:.3f})"

        return None

    def _wait_and_resolve(self, market_id: str, end_ts: int, question: str):
        """Wait for market to end, then do a quick resolution check.
        If Polymarket hasn't resolved yet (takes 5-10 min), move on immediately
        and let _resolve_open_trades() catch it next cycle — this way we never
        miss the next 5-minute market."""
        p(f"\n  Waiting for resolution: {question}")

        # Find the event slug from the trade
        event_slug = ""
        for trade in self.trader.get_open_trades():
            if trade.market_id == market_id:
                event_slug = trade.event_slug
                break

        # Wait for market window to end
        now = int(time.time())
        remaining = end_ts - now
        if remaining > 0:
            p(f"    Market ends in {remaining}s...")
            time.sleep(remaining + 2)

        # Quick resolution check (up to 30 seconds — don't block the next market)
        max_polls = 6
        for poll in range(1, max_polls + 1):
            resolved_market = self._fetch_market_via_slug(event_slug, market_id)
            if resolved_market and self.poly.is_resolved(resolved_market):
                winner = self.poly.extract_winner(resolved_market)
                if winner:
                    self._apply_resolution(market_id, winner)
                    return
            p(f"    Quick check... ({poll}/{max_polls})")
            time.sleep(5)

        p(f"    Not resolved yet — moving to next market. Will resolve automatically later.")

    def _apply_resolution(self, market_id: str, winner: str):
        """Apply a resolution result to an open trade."""
        for trade in self.trader.get_open_trades():
            if trade.market_id == market_id:
                won = trade.outcome.lower() == winner.lower()
                self.trader.resolve_trade(trade.trade_id, won)
                pnl = (trade.expected_value - trade.amount) if won else -trade.amount
                p()
                if won:
                    p(f"  >>> WIN!  Winner: {winner} | Our bet: {trade.outcome} | +${pnl:.2f}")
                    self._consecutive_losses = 0
                else:
                    p(f"  >>> LOSS  Winner: {winner} | Our bet: {trade.outcome} | -${trade.amount:.2f}")
                    self._consecutive_losses += 1
                    if self._consecutive_losses >= self.max_consecutive_losses:
                        p(f"  ⚠ {self._consecutive_losses} consecutive losses! Cooling down for {self.loss_cooldown_seconds}s...")
                        self._loss_cooldown_until = int(time.time()) + self.loss_cooldown_seconds
                return
        p(f"    Resolved: Winner = {winner} (no open trade for this market)")

    def _fetch_market_via_slug(self, event_slug: str, market_id: str) -> Optional[dict]:
        """Fetch a market by finding it within its event (via slug)."""
        if not event_slug:
            return None
        event = self.poly._fetch_event_by_slug(event_slug)
        if not event:
            return None
        for m in event.get("markets", []):
            cid = m.get("conditionId") or m.get("id", "")
            if cid == market_id:
                return m
        # If only one market in event, return it
        markets = event.get("markets", [])
        if len(markets) == 1:
            return markets[0]
        return None

    def _wait_until(self, target_ts: int, label: str):
        """Wait until a specific unix timestamp, showing countdown."""
        while True:
            now = int(time.time())
            remaining = target_ts - now
            if remaining <= 0:
                return
            p(f"    {label}: {remaining}s remaining...")
            time.sleep(min(10, remaining))

    def _resolve_open_trades(self):
        """Check if any open trades have resolved (using slug-based fetch).
        Also handles trades from previous sessions that may lack event_slug."""
        open_trades = self.trader.get_open_trades()
        if not open_trades:
            return

        p(f"  Checking {len(open_trades)} open trade(s) from previous session...")

        for trade in open_trades:
            slug = trade.event_slug
            # If no slug stored, try to reconstruct it from the market_id
            # by scanning recent past timestamps
            if not slug:
                slug = self._find_slug_for_trade(trade)

            market = self._fetch_market_via_slug(slug, trade.market_id) if slug else None

            # Fallback: scan recent past events to find this market
            if not market:
                market = self._scan_for_market(trade.market_id)

            if not market:
                p(f"    {trade.trade_id}: Could not find market data, skipping")
                continue
            if not self.poly.is_resolved(market):
                p(f"    {trade.trade_id}: Not yet resolved")
                continue
            winner = self.poly.extract_winner(market)
            if winner is None:
                p(f"    {trade.trade_id}: Resolved but winner unclear")
                continue
            won = trade.outcome.lower() == winner.lower()
            self.trader.resolve_trade(trade.trade_id, won)
            pnl = (trade.expected_value - trade.amount) if won else -trade.amount
            result = "WIN" if won else "LOSS"
            p(f"    {trade.trade_id}: {result} | Winner: {winner} | Bet: {trade.outcome} | P/L: ${pnl:+.2f}")
            if won:
                self._consecutive_losses = 0
            else:
                self._consecutive_losses += 1
                if self._consecutive_losses >= self.max_consecutive_losses:
                    p(f"  ⚠ {self._consecutive_losses} consecutive losses! Cooling down for {self.loss_cooldown_seconds}s...")
                    self._loss_cooldown_until = int(time.time()) + self.loss_cooldown_seconds

    def _find_slug_for_trade(self, trade) -> str:
        """Try to reconstruct the event slug for a trade without one."""
        # Scan recent 5-min slots (past hour)
        now = int(time.time())
        base = now - (now % 300)
        for offset in range(-12, 1):  # Past 60 minutes
            ts = base + offset * 300
            slug = f"btc-updown-5m-{ts}"
            event = self.poly._fetch_event_by_slug(slug)
            if not event:
                continue
            for m in event.get("markets", []):
                cid = m.get("conditionId") or m.get("id", "")
                if cid == trade.market_id:
                    # Save the slug for future use
                    trade.event_slug = slug
                    self.trader._save_history()
                    return slug
        return ""

    def _scan_for_market(self, market_id: str) -> Optional[dict]:
        """Scan recent past events to find a market by its conditionId."""
        now = int(time.time())
        base = now - (now % 300)
        for offset in range(-12, 1):
            ts = base + offset * 300
            slug = f"btc-updown-5m-{ts}"
            event = self.poly._fetch_event_by_slug(slug)
            if not event:
                continue
            for m in event.get("markets", []):
                cid = m.get("conditionId") or m.get("id", "")
                if cid == market_id:
                    return m
        return None

    def _print_banner(self):
        p()
        p("╔════════════════════════════════════════════════════════════╗")
        p("║       BTC 5-Min Up/Down Trading Bot  v2.0                ║")
        p("║       Edge-Based Strategy (Momentum + Fair Prob)         ║")
        p("╠════════════════════════════════════════════════════════════╣")
        p(f"║  Bias threshold: ±{self.bias_threshold}%  (strong: ±{self.strong_bias_threshold}%)        ║")
        p(f"║  Min edge:       {self.min_edge*100:.1f}% (after {self.est_fee_pct*100:.1f}% est. fees)                ║")
        p(f"║  Max buy price:  {self.max_buy_price}  |  Odds: {self.min_odds}x–{self.max_odds}x              ║")
        p(f"║  Daily loss cap: {self.daily_loss_limit_pct:.0%}  |  Max consec. losses: {self.max_consecutive_losses}       ║")
        p(f"║  Max spend:      ${self.max_spend:.2f}                                 ║")
        p("╚════════════════════════════════════════════════════════════╝")
        stats = self.trader.get_portfolio_stats()
        p(f"  Balance: ${stats['current_balance']:.2f} | Trades: {stats['total_trades']} "
          f"(W:{stats['won_trades']} L:{stats['lost_trades']} O:{stats['open_trades']})")

    def _print_signal(self, signal: TechnicalSignal):
        p(f"  ├─ BTC Price:  ${signal.current_price:,.2f}  ({signal.price_sources} sources, {signal.price_spread_pct:.3f}% spread)")
        p(f"  ├─ Momentum:   1m={signal.momentum_1m:+.3f}%  3m={signal.momentum_3m:+.3f}%  5m={signal.momentum_5m:+.3f}%")
        if signal.rsi_14 is not None:
            p(f"  ├─ RSI(14):    {signal.rsi_14:.1f}")
        p(f"  ├─ EMA trend:  {signal.ema_signal}")
        bias_icon = "●" if signal.bias_strength == "STRONG" else ("○" if signal.bias_strength == "MILD" else "—")
        p(f"  ├─ Bias:       {bias_icon} {signal.bias_strength} → {signal.direction}")
        p(f"  ├─ Fair prob:  {signal.fair_probability:.1%}")
        p(f"  └─ Confidence: {signal.confidence:.0%}")
        for r in signal.reasons:
            p(f"      • {r}")

    def _print_portfolio(self):
        stats = self.trader.get_portfolio_stats()
        pnl = stats['total_profit_loss']
        pnl_str = f"+${pnl:.2f}" if pnl >= 0 else f"-${abs(pnl):.2f}"
        total = stats['won_trades'] + stats['lost_trades']
        selectivity = f" | Selectivity: {total}/{total + self._markets_skipped}" if total + self._markets_skipped > 0 else ""
        streak = f" | Streak: {'L' if self._consecutive_losses > 0 else 'W'}{self._consecutive_losses if self._consecutive_losses > 0 else ''}"
        p(f"\n  PORTFOLIO: ${stats['current_balance']:.2f} ({pnl_str}) | "
          f"W:{stats['won_trades']} L:{stats['lost_trades']} O:{stats['open_trades']} | "
          f"Win rate: {stats['win_rate']:.0%}{selectivity}{streak}")

    def _print_final_report(self):
        stats = self.trader.get_portfolio_stats()
        pnl = stats['total_profit_loss']
        p()
        p("╔════════════════════════════════════════════════════════════╗")
        p("║                    FINAL REPORT                          ║")
        p("╠════════════════════════════════════════════════════════════╣")
        p(f"║  Total trades:  {stats['total_trades']:<40} ║")
        p(f"║  Won:           {stats['won_trades']:<40} ║")
        p(f"║  Lost:          {stats['lost_trades']:<40} ║")
        p(f"║  Open:          {stats['open_trades']:<40} ║")
        if stats['won_trades'] + stats['lost_trades'] > 0:
            p(f"║  Win rate:      {stats['win_rate']:.0%}{' ' * 38}║")
        p(f"║  Balance:       ${stats['current_balance']:.2f} (started ${stats['initial_balance']:.2f}){' ' * 15}║")
        p(f"║  Total P/L:     ${pnl:+.2f}{' ' * 35}║")
        p("╚════════════════════════════════════════════════════════════╝")


# ─── Entry point ─────────────────────────────────────────────────────────

if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="BTC 5-Min Up/Down Polymarket Bot")
    parser.add_argument("--config", default="config.yaml", help="Config file path")
    parser.add_argument("--dry-run", action="store_true", help="Single analysis cycle, no betting")
    args = parser.parse_args()

    bot = BTCBot(config_path=args.config)

    if args.dry_run:
        p("\n  DRY RUN: single analysis cycle\n")
        signal = bot.price_client.analyze()
        if signal:
            bot._print_signal(signal)
            market = bot.poly.find_next_market()
            if market:
                q = market.get("question", market.get("_event_title", ""))
                prices = PolymarketClient.parse_market_prices(market)
                p(f"\n  Next market: {q}")
                p(f"  Prices: Up={prices.get('Up', '?')}  Down={prices.get('Down', '?')}")
            else:
                p("  No upcoming market found.")
        else:
            p("  Technical analysis failed.")
    else:
        bot.run()
