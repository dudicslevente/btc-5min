# BTC 5-Minute Up/Down Polymarket Trading Bot

An automated trading bot for Polymarket's BTC 5-minute up/down prediction markets. Uses an edge-based value betting strategy with momentum analysis to identify profitable opportunities.

## 📋 Table of Contents

- [Overview](#overview)
- [Strategy](#strategy)
- [Features](#features)
- [Installation](#installation)
- [Configuration](#configuration)
- [Usage](#usage)
- [How It Works](#how-it-works)
- [Safety Features](#safety-features)
- [File Structure](#file-structure)
- [Performance Tracking](#performance-tracking)
- [Troubleshooting](#troubleshooting)
- [Disclaimer](#disclaimer)

## 🎯 Overview

This bot trades on Polymarket's 5-minute BTC price prediction markets:
- **Market Type**: Binary markets (Up/Down)
- **Timeframe**: 5-minute windows
- **Resolution**: "Up" if BTC price at end ≥ price at start, otherwise "Down"
- **Strategy**: Edge-based value betting with momentum analysis
- **Mode**: Paper trading (default) or live trading with real USDC via `--live`

### Market Structure

- **Slug Pattern**: `btc-updown-5m-{unix_timestamp}`
- **Outcomes**: `["Up", "Down"]`
- **Market Creation**: ~5-10 minutes before the 5-minute window starts
- **Resolution**: Via Chainlink BTC-USD price feed (takes 5-10 minutes after window ends)

## 🧠 Strategy

### Core Principle: Edge-Based Value Betting

The bot only trades when there's a **clear edge** over market odds. It uses momentum analysis to estimate fair probabilities and compares them to market prices.

### Key Components

1. **Momentum Detection** (Primary Signal)
   - Measures BTC price change over the last 3 minutes
   - If change < 0.08% → **FLAT** → skip (no trade)
   - If change ≥ 0.08% → detect directional bias

2. **Fair Probability Estimation**
   - **Mild bias** (0.08-0.15% move): 52% fair probability
   - **Strong bias** (>0.15% move): 55% fair probability
   - **Confirmation bonuses**: +1% for aligned 1m/5m momentum, +1% for EMA confirmation
   - **Penalties**: -2% for RSI extremes, -1% for high source spread, -2% for contradicting momentum

3. **Edge Calculation**
   ```
   Gross Edge = Fair Probability - Market Price
   Net Edge = Gross Edge - Estimated Fees (1.5%)
   ```

4. **Trading Filters** (all must pass)
   - ✅ Minimum confidence: ≥50%
   - ✅ Max buy price: ≤57 cents (never overpay)
   - ✅ Must buy below fair value (positive edge)
   - ✅ Minimum net edge: ≥2%
   - ✅ Odds range: 1.3x - 5.0x
   - ✅ Positive expected value: EV > 1.0

5. **Bet Sizing**
   - If balance > $10: bet 10% of balance
   - If balance ≤ $10: bet $1.00

### Trading Flow

```
1. Find next upcoming 5-minute market
2. Run technical analysis (multi-source BTC price + momentum)
3. Calculate edge vs market odds
4. If filters pass → place bet
5. If filters fail → re-check every N seconds until market ends (configurable)
6. Wait for resolution (5-10 min after market ends)
7. Repeat
```

## ✨ Features

- **Paper ↔ Live Mode**: Paper trading (simulation) by default, live USDC trading via `--live` flag
- **CLOB Orderbook Pricing**: Fetches live bid/ask from Polymarket's Central Limit Order Book for realistic trade-execution prices, with automatic fallback to Gamma API quoted prices
- **Multi-Source Price Data**: Averages prices from 4 exchanges (Binance, Coinbase, CoinGecko, Kraken)
- **Momentum Analysis**: 1m, 3m, and 5m price change calculations
- **Technical Indicators**: RSI(14), EMA crossovers (5 vs 20 period)
- **Selective Trading**: Skips flat/sideways markets entirely
- **Re-Evaluation**: Re-checks skipped markets at a configurable interval (default: 20s)
- **One-at-a-Time**: Only one open position at a time
- **Automatic Resolution**: Detects and resolves completed markets
- **Winnings Redemption**: Auto-redeems winning positions via CTF Exchange (live mode)
- **Safety Suite**: First-trade confirmation, bet caps, min balance, gas price guard, order timeouts
- **Comprehensive Logging**: Both console output and log files
- **Performance Tracking**: JSON and CSV exports

## 🚀 Installation

### Prerequisites

- Python 3.7 or higher
- pip (Python package manager)

### Step 1: Clone or Download

```bash
cd /path/to/btc-5min
```

### Step 2: Install Dependencies

```bash
cd btc-polybot
pip install -r requirements.txt
```

Or install manually:

```bash
pip install requests pyyaml tenacity
```

### Step 3: Configure Environment (for Live Trading)

If you plan to use live trading (real money), copy the example environment file:

```bash
cp .env.example .env
```

Then edit `.env` and add your Polygon wallet private key:

```
POLYMARKET_PRIVATE_KEY=your_private_key_here
```

**⚠️ SECURITY WARNING**: Never commit your `.env` file to git. It contains your private key!

### Step 4: Verify Installation

```bash
python btc_bot.py --dry-run
```

This will run a single analysis cycle without placing any bets.

## ⚙️ Configuration

Edit `config.yaml` to customize the bot's behavior:

```yaml
# ─── Trading Mode ─────────────────────────────────────────────
trading:
  mode: "paper"                  # "paper" (default) or "live"

# ─── Wallet / Live-Trading Config ─────────────────────────────
# Only used when mode = "live". Requires .env with POLYMARKET_PRIVATE_KEY.
wallet:
  chain_id: 137
  clob_host: "https://clob.polymarket.com"
  usdc_address: "0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174"
  ctf_exchange_address: "0x4bFb41d5B3570DeFd03C39a9A4D8dE6Bd8B8982E"

# Polymarket API settings
polymarket:
  gamma_host: "https://gamma-api.polymarket.com"
  clob_host: "https://clob.polymarket.com"        # CLOB orderbook endpoint
  max_orderbook_spread: 0.50   # Reject orderbook if bid-ask spread > 50%

# Strategy settings
strategy:
  bias_threshold: 0.08          # Min % change to detect bias
  strong_bias_threshold: 0.15   # Threshold for "strong" bias
  lookback_minutes: 3
  min_edge: 0.02                # 2% minimum net edge (after fees)
  est_fee_pct: 0.015            # 1.5% estimated fees + slippage
  max_buy_price: 0.57           # Never pay more than 57 cents
  min_confidence: 0.50
  min_odds: 1.3
  max_odds: 5.0

# Safety Features
safety:
  daily_loss_limit_pct: 1.00          # Max session loss before stopping
  max_consecutive_losses: 5           # Pause after N consecutive losses
  loss_cooldown_seconds: 600          # 10-minute cooldown
  # ── Live-mode specific ──
  require_confirmation: true           # Prompt before first live trade
  min_balance_usd: 5.0                 # Stop if USDC below this
  max_single_bet_usd: 20.0            # Hard cap per trade
  max_slippage_pct: 5.0                # Warn if fill deviates > 5%
  max_gas_price_gwei: 100.0            # Skip if Polygon gas is too high
  order_timeout_seconds: 60            # Cancel unfilled orders after this

# Runtime
runtime:
  log_level: "INFO"
  log_file: "btc-bot.log"
  poll_interval: 20
  recheck_interval: 20
  min_bet_window: 30
```

### Configuration Tips

- **Lower `bias_threshold`**: More trades, but less selective
- **Higher `min_edge`**: Fewer trades, but higher quality
- **Lower `max_buy_price`**: More conservative, better risk/reward
- **Adjust `daily_loss_limit_pct`**: Based on your risk tolerance
- **Lower `poll_interval`**: Check for new markets more frequently
- **Lower `recheck_interval`**: Re-evaluate skipped markets more often
- **Higher `min_bet_window`**: Avoid betting close to market end (less risky)

## 📖 Usage

### Trading Modes

The bot supports two modes:

1. **Paper Trading** (default): Simulated trading with virtual balance
2. **Live Trading**: Real money trading on Polymarket (requires wallet setup)

### Basic Commands

#### Run the Bot (Paper Trading - Default)

```bash
python btc_bot.py
```

The bot will:
- Load configuration from `config.yaml`
- Run in paper trading mode (simulation)
- Resume from previous session (if trades exist)
- Continuously monitor and trade markets
- Display real-time dashboard

#### Run the Bot (Live Trading)

```bash
python btc_bot.py --live
```

**⚠️ WARNING**: This uses REAL MONEY. Make sure you:
- Have funded your Polygon wallet with USDC
- Have tested thoroughly in paper mode
- Understand the risks
- Have set appropriate safety limits in `config.yaml`

The bot will:
- Validate wallet connection and balance
- Require confirmation for first trade
- Place real orders on Polymarket
- Track actual positions and P/L

#### Dry Run Mode

```bash
python btc_bot.py --dry-run
```

Shows what would happen without executing trades. Useful for:
- Testing configuration
- Verifying API connections
- Understanding the analysis output
- Testing live mode safely (use `--live --dry-run`)

#### Custom Config File

```bash
python btc_bot.py --config my_config.yaml
```

### Stopping the Bot

Press `Ctrl+C` to stop gracefully. The bot will:
- Save current state
- Display final report
- Keep all trades in history

### Command Line Arguments

```
python btc_bot.py [OPTIONS]

Options:
  --config PATH     Path to config file (default: config.yaml)
  --dry-run         Show what would happen without placing trades
  --live            Force live trading mode (overrides config)
  -h, --help        Show help message
```

## 🔄 How It Works

### 1. Market Discovery

The bot finds the next upcoming 5-minute market by:
- Calculating current 5-minute slot boundaries
- Checking Polymarket **Gamma API** for markets with pattern `btc-updown-5m-{timestamp}`
- Selecting the first active, unresolved market

### 2. Technical Analysis

For each market, the bot:

1. **Fetches Multi-Source Prices**
   - Queries Binance, Coinbase, CoinGecko, Kraken
   - Averages prices for accuracy
   - Calculates spread between sources

2. **Computes Momentum**
   - 1-minute: Latest price change
   - 3-minute: Primary bias signal (most important)
   - 5-minute: Longer-term trend

3. **Calculates Technical Indicators**
   - RSI(14): Overbought/oversold conditions
   - EMA(5) vs EMA(20): Trend direction

4. **Determines Bias**
   - If 3m momentum < threshold → FLAT (skip)
   - If 3m momentum ≥ threshold → detect direction (Up/Down)
   - Adjust fair probability based on strength and confirmations

### 3. Edge Evaluation (with CLOB Orderbook Pricing)

For each signal:

1. **Calculate Fair Probability**: Based on momentum and indicators
2. **Get Live Market Price via CLOB Orderbook**:
   ```
   Market Discovery → Gamma API (quoted prices)
        ↓
   Trade Execution → CLOB /book endpoint (live orderbook)
        ↓
   Fallback        → Quoted prices from Gamma if orderbook unavailable
   ```
   - Extracts token IDs from the Gamma API response (`clobTokenIds`)
   - Fetches the live orderbook from `https://clob.polymarket.com/book`
   - Uses the **best ask** (lowest sell price) as the buy price
   - Falls back to Gamma quoted prices if: no token ID, no sell-side liquidity, spread >50%, or ask price diverges significantly from quoted price
3. **Compute Edge**: `Fair Prob - Market Price (ask) - Fees`
4. **Check Filters**: All 6 filters must pass
5. **Place Bet or Skip**: Based on filter results

### 4. Re-Evaluation Loop

If a market is initially skipped:
- Bot re-checks every `recheck_interval` seconds (default: 20s, configurable in `config.yaml`)
- Re-runs analysis (prices/momentum may change)
- Places bet if conditions become favorable
- Stops checking in last `min_bet_window` seconds (default: 30s, configurable)

### 5. Resolution

After placing a bet:
- Bot waits for market window to end
- Polls Polymarket API for resolution (up to 30 seconds)
- If resolved: Updates trade status, calculates P/L
- If not resolved yet: Moves to next market, resolves later

## 🛡️ Safety Features

### 1. Daily Loss Limit

- **Default**: 20% of starting balance
- **Action**: Bot stops trading if session losses exceed limit
- **Purpose**: Prevents catastrophic drawdowns

### 2. Consecutive Loss Cooldown

- **Trigger**: 5 consecutive losses
- **Action**: 10-minute pause before next trade
- **Purpose**: Prevents revenge trading and emotional decisions

### 3. One-at-a-Time Trading

- Only one open position at a time
- Waits for resolution before next trade
- Prevents over-leveraging

### 4. Conservative Bet Sizing

- Maximum 10% of balance per trade
- Minimum $1 when balance is low
- Prevents large single-trade losses

### 5. Price Validation

- Multi-source price averaging
- Spread checking (flags if exchanges disagree)
- Prevents bad data from causing losses

## 📁 File Structure

```
btc-5min/
├── README.md                 # This file
├── requirements.txt          # Python dependencies
└── btc-polybot/
    ├── btc_bot.py           # Main bot logic
    ├── btc_price.py         # Price fetching & technical analysis
    ├── trader.py            # Trading simulator (paper mode)
    ├── live_trader.py       # Live trading implementation
    ├── wallet.py            # Wallet management & authentication
    ├── config.yaml          # Configuration file
    ├── .env.example         # Environment variables template
    ├── .env                 # Your secrets (private key) - NOT in git
    ├── .gitignore           # Git ignore rules
    ├── trading_history.json # Trade history (JSON)
    ├── trading_results.csv  # Trade history (CSV)
    └── btc-bot.log          # Log file
```

### File Descriptions

- **`btc_bot.py`**: Main entry point, orchestrates the trading loop, handles mode switching
- **`btc_price.py`**: Multi-source price fetching, momentum calculation, technical indicators
- **`trader.py`**: Paper trading simulator, trade management, P/L tracking, TraderInterface base class
- **`live_trader.py`**: Live trading implementation, places real orders via CLOB API
- **`wallet.py`**: Wallet management, ClobClient initialization, balance queries, API credential derivation
- **`config.yaml`**: All configurable parameters (strategy, safety, wallet settings)
- **`.env`**: Your private key and API credentials (never commit to git!)
- **`.env.example`**: Template showing required environment variables
- **`trading_history.json`**: Complete trade history with metadata (includes tx hashes in live mode)
- **`trading_results.csv`**: Human-readable trade log with summary stats (includes gas costs in live mode)
- **`btc-bot.log`**: Detailed execution logs

## 📊 Performance Tracking

### Trade History (JSON)

`trading_history.json` contains:
- All trades with full metadata
- Current balance
- Trade status (OPEN, WON, LOST)

### Trade Results (CSV)

`trading_results.csv` includes:
- Individual trade details
- Profit/loss per trade
- Summary statistics:
  - Total trades, wins, losses
  - Win rate
  - Total P/L
  - Biggest win
  - Consecutive streaks

### Portfolio Stats

The bot displays real-time stats:
```
Balance: $X.XX | Session P/L: $X.XX
W:XX L:XX O:XX | Win rate: XX%
```

### Viewing Results

```bash
# View CSV in spreadsheet
open trading_results.csv

# View JSON
cat trading_history.json | python -m json.tool

# View logs
tail -f btc-bot.log
```

## 🔧 Troubleshooting

### Bot Can't Find Markets

**Problem**: "No upcoming market found"

**Solutions**:
- Check internet connection
- Verify Polymarket API is accessible
- Markets may not be created yet (wait 5-10 min)
- Check if markets are being created for current time slot

### Price Fetching Fails

**Problem**: "Could not fetch BTC price from any source"

**Solutions**:
- Check internet connection
- Verify exchange APIs are accessible
- Some exchanges may be rate-limiting (bot will retry)
- Check firewall/proxy settings

### Analysis Always Returns FLAT

**Problem**: Bot never finds trades

**Solutions**:
- Lower `bias_threshold` in config (try 0.05)
- Check if BTC is actually moving (may be very flat market)
- Review logs to see momentum values
- Adjust `min_edge` if too restrictive

### Trades Not Resolving

**Problem**: Open trades stay unresolved

**Solutions**:
- Polymarket resolution takes 5-10 minutes after market ends
- Bot will check on next cycle
- Verify market actually resolved on Polymarket website
- Check logs for resolution errors

### Balance Issues

**Problem**: Balance seems incorrect

**Solutions**:
- Check `trading_history.json` for all trades
- Verify resolved trades have correct status
- Manually check CSV for P/L calculations
- Reset by deleting `trading_history.json` (starts fresh at $100)

### High Number of Skipped Markets

**Problem**: Bot skips most markets

**Solutions**:
- This is **normal** - bot is selective by design
- Lower `min_edge` to be less selective
- Lower `bias_threshold` to catch smaller moves
- Review logs to see why markets are skipped

### Live Trading Issues

**Problem**: "POLYMARKET_PRIVATE_KEY not found"

**Solutions**:
- Create `.env` file from `.env.example`
- Add your Polygon wallet private key to `.env`
- Ensure `.env` file is in the `btc-polybot/` directory
- Never commit `.env` to git

**Problem**: "Insufficient balance" or "Balance $0.00"

**Solutions**:
- Fund your Polygon wallet with USDC
- Verify balance on Polygon explorer
- Check that you're using the correct wallet address
- Ensure USDC is on Polygon mainnet (not Ethereum)

**Problem**: "Failed to derive API credentials"

**Solutions**:
- Check that your private key is correct (64 hex characters, optionally prefixed with 0x)
- Verify internet connection
- Check that CLOB API is accessible
- Try manually setting API credentials in `.env` (they'll be shown after first successful derivation)

**Problem**: Orders not filling

**Solutions**:
- Check orderbook liquidity (bot will show if using fallback prices)
- Increase `order_timeout_seconds` if orders are being cancelled too quickly
- Review `max_slippage_pct` setting - may be rejecting fills
- Check Polygon network status and gas prices

## 🔐 Live Trading Setup

### Prerequisites

1. **Polygon Wallet**: You need a Polygon wallet with USDC funded
2. **Private Key**: Export your wallet's private key (keep it secure!)
3. **USDC Balance**: Fund your wallet with USDC on Polygon (minimum recommended: $20-50)

### Setup Steps

1. **Create `.env` file**:
   ```bash
   cp .env.example .env
   ```

2. **Add your private key** to `.env`:
   ```
   POLYMARKET_PRIVATE_KEY=0x...your_private_key_here...
   ```

3. **Fund your wallet**:
   - Send USDC to your Polygon wallet address
   - Verify balance: The bot will check on startup

4. **Configure safety limits** in `config.yaml`:
   ```yaml
   safety:
     max_single_bet_usd: 20.0      # Max bet per trade
     min_balance_usd: 5.0          # Stop if balance drops below this
     order_timeout_seconds: 60     # Cancel unfilled orders after this
     max_slippage_pct: 5.0         # Reject if slippage > this
     max_gas_price_gwei: 100.0     # Skip trades if gas too high
   ```

5. **Test in dry-run mode first**:
   ```bash
   python btc_bot.py --live --dry-run
   ```

6. **Start live trading**:
   ```bash
   python btc_bot.py --live
   ```

### Security Best Practices

- **Never share your private key**: Keep `.env` file secure and never commit it to git
- **Use a dedicated wallet**: Don't use your main wallet - create a separate trading wallet
- **Start small**: Begin with small amounts to test the system
- **Monitor closely**: Watch the bot's first few trades carefully
- **Set limits**: Use the safety features in `config.yaml` to limit risk
- **Keep backups**: Backup your `.env` file securely (encrypted)

### Winnings Redemption

The bot automatically redeems winnings from resolved markets:
- On startup: Checks for any unredeemed winning positions
- After resolution: Automatically calls `redeemPositions` on the CTF Exchange contract
- Manual redemption: You can also redeem manually via the Polymarket UI

## ⚠️ Disclaimer

**IMPORTANT**: This bot involves **REAL MONEY** when used in live mode.

- **High Risk**: Cryptocurrency markets are highly volatile and unpredictable
- **No Guarantees**: Past performance does not guarantee future results
- **Not Financial Advice**: This is not investment or trading advice
- **Use at Your Own Risk**: The authors are not responsible for any losses
- **Test First**: Always test thoroughly in paper mode before using real money
- **Start Small**: Begin with small amounts to understand the system

### Limitations

- **API Dependencies**: Relies on external APIs (Polymarket, exchanges, blockchain RPC)
- **Market Conditions**: Strategy may not work in all market conditions
- **Network Issues**: Blockchain transactions can fail or be delayed
- **Gas Costs**: Polygon gas fees apply to all transactions
- **Slippage**: Actual fill prices may differ from expected prices

## 📝 License

This project is provided as-is for educational purposes. Use at your own risk.

## 🤝 Contributing

Feel free to:
- Report bugs
- Suggest improvements
- Submit pull requests
- Share your results

## 📧 Support

For issues or questions:
1. Check the [Troubleshooting](#troubleshooting) section
2. Review the logs (`btc-bot.log`)
3. Check configuration settings
4. Verify all dependencies are installed

---

**Happy Trading! 🚀**

*Always do your own research and never risk more than you can afford to lose.*

