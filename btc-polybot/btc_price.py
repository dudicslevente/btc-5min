"""
Multi-source BTC price client with momentum-based bias detection.

Strategy inspired by a proven Polymarket BTC bot:
  - Uses simple momentum (price change over last 3 minutes)
  - Detects CLEAR directional bias before trading
  - Skips flat/sideways markets entirely
  - Estimates conservative fair probabilities
  - Only trades when real edge exists vs market odds

Fetches real-time BTC price from multiple free APIs:
  - Binance (primary, fastest)
  - Coinbase (backup)
  - CoinGecko (backup)
  - Kraken (backup)
"""
import logging
import time
from dataclasses import dataclass, field
from typing import List, Optional, Dict, Tuple
from collections import deque

import requests
from tenacity import retry, stop_after_attempt, wait_exponential

log = logging.getLogger(__name__)


@dataclass
class PricePoint:
    """A single BTC price observation."""
    timestamp: float       # Unix timestamp
    price_usd: float       # BTC price in USD
    source: str            # Which API this came from


@dataclass
class TechnicalSignal:
    """Aggregated technical analysis signal."""
    current_price: float          # Multi-source averaged current price
    price_sources: int            # How many sources agreed
    price_spread_pct: float       # % spread between highest and lowest source
    momentum_5m: float            # 5-min price change %
    momentum_1m: float            # 1-min price change %
    momentum_3m: float            # 3-min price change % (primary bias signal)
    rsi_14: Optional[float]       # 14-period RSI (None if not enough data)
    ema_signal: str               # "bullish", "bearish", or "neutral"
    direction: str                # "Up", "Down", or "FLAT" - our prediction
    confidence: float             # 0.0 to 1.0
    fair_probability: float       # Our estimated fair prob for the direction
    bias_strength: str            # "NONE", "MILD", or "STRONG"
    reasons: List[str]            # Human-readable reasons for the signal


class BTCPriceClient:
    """Fetches BTC price from multiple sources and computes technicals."""

    def __init__(self, timeout: int = 10):
        self.timeout = timeout
        self._session = requests.Session()
        # Price history for technical analysis (1-min granularity)
        self._price_history: deque = deque(maxlen=60)  # Keep ~60 min of data
        self._last_fetch_time: float = 0

    @retry(stop=stop_after_attempt(2), wait=wait_exponential(min=0.5, max=3))
    def _fetch_coingecko(self) -> Optional[float]:
        """Fetch BTC price from CoinGecko."""
        try:
            url = "https://api.coingecko.com/api/v3/simple/price"
            resp = self._session.get(url, params={
                "ids": "bitcoin",
                "vs_currencies": "usd"
            }, timeout=self.timeout)
            resp.raise_for_status()
            data = resp.json()
            price = data.get("bitcoin", {}).get("usd")
            return float(price) if price else None
        except Exception as e:
            log.debug(f"CoinGecko failed: {e}")
            return None

    @retry(stop=stop_after_attempt(2), wait=wait_exponential(min=0.5, max=3))
    def _fetch_binance(self) -> Optional[float]:
        """Fetch BTC price from Binance."""
        try:
            url = "https://api.binance.com/api/v3/ticker/price"
            resp = self._session.get(url, params={"symbol": "BTCUSDT"}, timeout=self.timeout)
            resp.raise_for_status()
            data = resp.json()
            return float(data.get("price", 0))
        except Exception as e:
            log.debug(f"Binance failed: {e}")
            return None

    @retry(stop=stop_after_attempt(2), wait=wait_exponential(min=0.5, max=3))
    def _fetch_coinbase(self) -> Optional[float]:
        """Fetch BTC price from Coinbase."""
        try:
            url = "https://api.coinbase.com/v2/prices/BTC-USD/spot"
            resp = self._session.get(url, timeout=self.timeout)
            resp.raise_for_status()
            data = resp.json()
            return float(data.get("data", {}).get("amount", 0))
        except Exception as e:
            log.debug(f"Coinbase failed: {e}")
            return None

    @retry(stop=stop_after_attempt(2), wait=wait_exponential(min=0.5, max=3))
    def _fetch_kraken(self) -> Optional[float]:
        """Fetch BTC price from Kraken."""
        try:
            url = "https://api.kraken.com/0/public/Ticker"
            resp = self._session.get(url, params={"pair": "XBTUSD"}, timeout=5)
            resp.raise_for_status()
            data = resp.json()
            result = data.get("result", {})
            for key in result:
                last_price = result[key].get("c", [None])[0]
                if last_price:
                    return float(last_price)
            return None
        except Exception as e:
            log.debug(f"Kraken failed: {e}")
            return None

    def _fetch_binance_klines(self, interval: str = "1m", limit: int = 30) -> List[Tuple[float, float]]:
        """Fetch recent BTC klines (candles) from Binance for technical analysis.
        Returns: list of (timestamp, close_price) tuples.
        """
        try:
            url = "https://api.binance.com/api/v3/klines"
            resp = self._session.get(url, params={
                "symbol": "BTCUSDT",
                "interval": interval,
                "limit": limit,
            }, timeout=self.timeout)
            resp.raise_for_status()
            data = resp.json()
            result = []
            for candle in data:
                ts = candle[0] / 1000.0  # Convert ms to seconds
                close = float(candle[4])
                result.append((ts, close))
            return result
        except Exception as e:
            log.debug(f"Binance klines failed: {e}")
            return []

    def get_multi_source_price(self) -> Tuple[Optional[float], int, float]:
        """
        Fetch BTC price from all sources and average them.
        Returns: (avg_price, n_sources, spread_pct)
        """
        prices = []

        fetchers = [
            ("coingecko", self._fetch_coingecko),
            ("binance", self._fetch_binance),
            ("coinbase", self._fetch_coinbase),
            ("kraken", self._fetch_kraken),
        ]

        for name, fetcher in fetchers:
            try:
                price = fetcher()
                if price and price > 0:
                    prices.append(price)
                    log.debug(f"  {name}: ${price:.2f}")
            except Exception:
                pass

        if not prices:
            return None, 0, 0.0

        avg = sum(prices) / len(prices)
        spread_pct = ((max(prices) - min(prices)) / avg * 100) if len(prices) > 1 else 0.0

        # Record in history
        now = time.time()
        self._price_history.append(PricePoint(
            timestamp=now, price_usd=avg, source="multi"
        ))
        self._last_fetch_time = now

        return avg, len(prices), spread_pct

    def _compute_rsi(self, prices: List[float], period: int = 14) -> Optional[float]:
        """Compute RSI from a list of prices."""
        if len(prices) < period + 1:
            return None

        deltas = [prices[i] - prices[i - 1] for i in range(1, len(prices))]
        recent = deltas[-(period):]

        gains = [d for d in recent if d > 0]
        losses = [-d for d in recent if d < 0]

        avg_gain = sum(gains) / period if gains else 0
        avg_loss = sum(losses) / period if losses else 0

        if avg_loss == 0:
            return 100.0
        rs = avg_gain / avg_loss
        rsi = 100.0 - (100.0 / (1.0 + rs))
        return rsi

    def _compute_ema(self, prices: List[float], period: int) -> float:
        """Compute EMA of the last N prices."""
        if not prices:
            return 0.0
        if len(prices) < period:
            return sum(prices) / len(prices)

        k = 2.0 / (period + 1)
        ema = prices[0]
        for p in prices[1:]:
            ema = p * k + ema * (1 - k)
        return ema

    def analyze(self, bias_threshold: float = 0.08, strong_threshold: float = 0.15,
                 lookback_minutes: int = 3) -> Optional[TechnicalSignal]:
        """
        Perform momentum-based analysis inspired by the proven reference bot.

        Core logic:
        1. Fetch multi-source current price
        2. Get 1-minute candle history from Binance
        3. Compute 3-minute price change (primary bias signal)
        4. If change < threshold → FLAT → skip (no trade)
        5. If change >= threshold → estimate fair probability

        Args:
            bias_threshold: Min % move to detect directional bias (default 0.08%)
            strong_threshold: % move threshold for "strong" bias (default 0.15%)
            lookback_minutes: How far back to measure price change (default 3)

        Returns: TechnicalSignal or None if insufficient data.
        """
        # Step 1: Get current multi-source price
        current_price, n_sources, spread_pct = self.get_multi_source_price()
        if current_price is None:
            log.warning("Could not fetch BTC price from any source")
            return None

        # Step 2: Get candle history for technicals
        klines = self._fetch_binance_klines(interval="1m", limit=30)
        if len(klines) < 5:
            log.warning(f"Only {len(klines)} candles available, need at least 5")
            return None

        close_prices = [p for _, p in klines]

        # Step 3: Compute momentum at different timeframes
        momentum_3m = 0.0
        if len(close_prices) >= lookback_minutes + 1:
            past_price = close_prices[-(lookback_minutes + 1)]
            momentum_3m = (close_prices[-1] - past_price) / past_price * 100

        momentum_5m = 0.0
        if len(close_prices) >= 6:
            momentum_5m = (close_prices[-1] - close_prices[-6]) / close_prices[-6] * 100

        momentum_1m = 0.0
        if len(close_prices) >= 2:
            momentum_1m = (close_prices[-1] - close_prices[-2]) / close_prices[-2] * 100

        # RSI (for display / secondary confirmation, not primary signal)
        rsi = self._compute_rsi(close_prices, period=14)

        # EMA crossover (for display / secondary confirmation)
        ema_short = self._compute_ema(close_prices, 5)
        ema_long = self._compute_ema(close_prices, 20)
        if ema_short > ema_long * 1.0001:
            ema_signal = "bullish"
        elif ema_short < ema_long * 0.9999:
            ema_signal = "bearish"
        else:
            ema_signal = "neutral"

        # Step 4: Determine bias from 3-minute momentum (primary signal)
        direction, bias_strength, fair_prob, confidence, reasons = self._detect_bias(
            momentum_3m, momentum_1m, momentum_5m, rsi, ema_signal,
            bias_threshold, strong_threshold, n_sources, spread_pct
        )

        return TechnicalSignal(
            current_price=current_price,
            price_sources=n_sources,
            price_spread_pct=round(spread_pct, 4),
            momentum_5m=round(momentum_5m, 4),
            momentum_1m=round(momentum_1m, 4),
            momentum_3m=round(momentum_3m, 4),
            rsi_14=round(rsi, 2) if rsi is not None else None,
            ema_signal=ema_signal,
            direction=direction,
            confidence=round(confidence, 3),
            fair_probability=round(fair_prob, 3),
            bias_strength=bias_strength,
            reasons=reasons,
        )

    def _detect_bias(
        self, mom_3m, mom_1m, mom_5m, rsi, ema_signal,
        bias_threshold, strong_threshold, n_sources, spread_pct
    ) -> Tuple[str, str, float, float, List[str]]:
        """
        Momentum-first bias detection inspired by the reference bot.

        Key principle: Only trade when there's a CLEAR directional signal.
        If BTC is flat/sideways → return "FLAT" → bot skips the market.

        Fair probability tiers (conservative):
          - Mild bias (0.08-0.15% move):   52% fair prob
          - Strong bias (>0.15% move):     55% fair prob
          - Confirmed by other indicators: +1-2% bonus

        Returns: (direction, bias_strength, fair_probability, confidence, reasons)
        """
        abs_change_3m = abs(mom_3m)
        reasons = []

        # ─── PRIMARY CHECK: Is there a clear bias? ───
        if abs_change_3m < bias_threshold:
            reasons.append(f"3m change {mom_3m:+.3f}% within ±{bias_threshold}% → FLAT")
            return "FLAT", "NONE", 0.50, 0.0, reasons

        # Determine direction from 3m momentum
        direction = "Up" if mom_3m > 0 else "Down"

        # ─── Determine bias strength ───
        if abs_change_3m >= strong_threshold:
            bias_strength = "STRONG"
            fair_prob = 0.55  # Strong momentum → 55% continuation
            reasons.append(f"STRONG {direction} bias: 3m change {mom_3m:+.3f}% (>{strong_threshold}%)")
        else:
            bias_strength = "MILD"
            fair_prob = 0.52  # Mild momentum → 52% continuation
            reasons.append(f"MILD {direction} bias: 3m change {mom_3m:+.3f}% (>{bias_threshold}%)")

        # ─── CONFIRMATION BONUSES (small adjustments) ───

        # 1-min momentum confirms direction? (+1% fair prob)
        if (direction == "Up" and mom_1m > 0.02) or (direction == "Down" and mom_1m < -0.02):
            fair_prob += 0.01
            reasons.append(f"1m momentum confirms ({mom_1m:+.3f}%): +1%")

        # 5-min momentum confirms direction? (+1% fair prob)
        if (direction == "Up" and mom_5m > 0.05) or (direction == "Down" and mom_5m < -0.05):
            fair_prob += 0.01
            reasons.append(f"5m momentum confirms ({mom_5m:+.3f}%): +1%")

        # EMA confirms direction? (+1% fair prob)
        if (direction == "Up" and ema_signal == "bullish") or (direction == "Down" and ema_signal == "bearish"):
            fair_prob += 0.01
            reasons.append(f"EMA trend confirms ({ema_signal}): +1%")

        # RSI extreme → contrarian penalty
        if rsi is not None:
            if (direction == "Up" and rsi > 75) or (direction == "Down" and rsi < 25):
                fair_prob -= 0.02
                reasons.append(f"RSI extreme ({rsi:.0f}) → reversal risk: -2%")

        # ─── PENALTIES ───

        # High source spread = exchanges disagree
        if spread_pct > 0.15:
            fair_prob -= 0.01
            reasons.append(f"High source spread ({spread_pct:.3f}%): -1%")

        # Contradicting 1-min momentum (direction just reversed?)
        if (direction == "Up" and mom_1m < -0.03) or (direction == "Down" and mom_1m > 0.03):
            fair_prob -= 0.02
            reasons.append(f"1m momentum contradicts ({mom_1m:+.3f}%): -2%")

        # Sanity clamp: never estimate > 60% or < 48%
        fair_prob = max(0.48, min(0.60, fair_prob))

        # Confidence = roughly how much we trust this signal
        # Based on absolute change strength and confirmations
        confidence = min(0.95, fair_prob + 0.05)

        return direction, bias_strength, fair_prob, confidence, reasons
