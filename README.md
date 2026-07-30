# pmq — automated prediction-market trading

Fully automated scan → signal → risk-check → execute → settle loop over
Polymarket and Kalshi. Runs in **paper mode by default**, filling simulated
orders against real live order-book depth so results are honest about
slippage and liquidity.

## Quick start

```
python -m pmq scan       # one scan, print signals, trade nothing
python -m pmq once       # one full trade cycle (paper), then exit
python -m pmq run        # continuous loop (or double-click run_trader.bat)
python -m pmq status     # portfolio, P&L, recent activity
python -m pmq dashboard  # dashboard only, without trading
```

**Dashboard: <http://127.0.0.1:8787>** — equity curve, positions, trades,
settlements, live log; served by the trading loop itself (localhost only),
auto-refreshes every 15s.

State lives in `pmq.db` (SQLite). Log lines go to the `runlog` table and
stdout.

Autostart is already set up: a shortcut in the user Startup folder
(`shell:startup` → `pmq-trader.lnk`) launches `run_trader.bat` minimized at
every logon (`schtasks /create /sc onlogon` needs admin on this machine and
was denied). **Delete that shortcut to disable autostart.** A singleton
guard (localhost port 47831) makes accidental double-starts exit cleanly.

Dependencies: `pip install -r requirements.txt` (paper mode needs only
`requests`). To run it 24/7 on a Linux box instead of a desktop, see
[deploy/README.md](deploy/README.md) — systemd unit, SSH tunnel for the
dashboard, and how to carry the paper track record across. Note the singleton
guard is per-machine: two hosts running the loop will diverge into two
unrelated track records.

## Strategies

| Strategy | Edge | Risk |
|---|---|---|
| `pm_binary_arb` | YES ask + NO ask < $1 in one Polymarket market → buy both, collect $1 at resolution | ~riskless if both legs fill |
| `pm_negrisk_arb` | Mutually-exclusive multi-outcome event whose YES asks sum < $1 → buy all | riskless **only if outcomes are exhaustive**; a bid-sum ≥ 0.97 filter rejects events like "Nobel winner" where listed outcomes don't cover the field |
| `xplat_arb` | Same event priced differently on Kalshi vs Polymarket → buy the cheap side of each | resolution-criteria mismatch is the real risk; pairs live in `pairs.json` and only `"confirmed": true` pairs trade. Paper self-confirms near-identical question text (sim ≥ 0.98); live always requires a human to read both venues' resolution rules and set `confirmed` manually. Example trap the gate caught: PM "Satoshi moves Bitcoin **in 2026**" vs Kalshi "**by 2027**" — 0.85 similar, different bets |
| `favorite_decay` | Favorite-longshot bias: heavy favorites (94–98.5c) near resolution are systematically underpriced | real tail risk — one loss costs ~25 wins; hard-capped at $100/position, 10 concurrent. The prior PolySniper project's 13.5k-trade dataset showed ≥90c fills barely beat breakeven at scale ("trap zone") — this strategy must prove its realized edge on the dashboard or get cut. Weather markets excluded (weather_lag owns them) |
| `weather_lag` | Ported from the prior weather/kalshiweather projects (their one consistently profitable edge: NO trades 77.6% WR): buy NO on Kalshi daily temperature markets only when the already-recorded NWS station observation makes YES mathematically impossible but NO still trades ≤ 97c | market-lag arbitrage, not forecasting. Inherits their debugged mechanics: round-half-up strike boundaries (±0.5°F), local-standard-time climate days, provisional-high-only-rises / low-only-falls asymmetry, 0.25°F revision buffer, end-of-day "greater" NO disabled |
| `pm_weather_lag` | Same lag edge on Polymarket's ~45-city daily temperature markets, using public airport METARs (aviationweather.gov) as the observation feed | METARs are a **proxy**: Polymarket resolves per-city sources (Hong Kong Observatory, WU, etc.) that can read 1-2°C off the airport. Buffers are therefore fat (2.0°C / 1.5°F) and the dashboard's per-strategy table measures the proxy miss rate before any scale-up |
| `pm_mint_arb` | Sell side of complement arb: when YES bid + NO bid > $1 + fees (or a negRisk event's YES bids sum > $1), mint sets for $1 and sell both legs — instant riskless profit, no position held | paper models the round trip synchronously; live would need CTF split transactions (not implemented — live logs and skips) |

**Fees:** since mid-2026 most Polymarket markets carry `takerBaseFee=1000`
(10% × min(p, 1−p) per share). All strategy edge math and paper fills are
fee-aware; strategies read each market's fee field rather than assuming zero.

True arbs are scarce and last seconds-to-minutes; expect most cycles to fill
nothing. That is correct behavior, not a bug.

## Risk controls (engine/risk.py — every order passes through)

- **Kill switch**: create a file named `KILL` in this folder → all trading halts
- **Daily loss limit**: 3% of equity → halts for the UTC day
- Per-position cap 5% of equity, per-strategy cap 25%, total exposure cap 80%
- Absolute per-order cap $250 ($100 for favorite_decay)

Tune everything in `config.json`.

## Going live (real money)

Deliberately requires two independent switches plus credentials — paper
results should look good for **at least a few weeks** first, and note paper
fills are optimistic (no queue competition; arb baskets fill atomically in
paper but can leg-out live).

1. `config.json`: `"mode": "live"`
2. Environment: `I_UNDERSTAND_LIVE_TRADING_RISKS=yes`
3. Credentials (env vars, never written to disk):
   - Kalshi: `KALSHI_API_KEY_ID` + `KALSHI_PRIVATE_KEY_PATH` (RSA key from
     kalshi.com → account → API); `python -m pip install cryptography`
   - Polymarket: `POLYMARKET_PRIVATE_KEY` (Polygon wallet holding USDC) +
     `POLYMARKET_FUNDER_ADDRESS`; `python -m pip install py-clob-client`
4. Review every `pairs.json` entry before setting `"confirmed": true` —
   read both markets' resolution rules; subtle mismatches turn "arbitrage"
   into a directional bet.
5. Start with tiny caps (`max_order_usd`: 10–20) and watch the first days.

Account eligibility, jurisdiction rules, and taxes are on you. Kalshi is
CFTC-regulated in the US; Polymarket availability depends on where you are.

## Architecture

```
pmq/
  http.py               shared session (browser UA — Polymarket 403s python UA)
  models.py             OrderBook / Signal / Fill
  data/polymarket.py    Gamma (metadata) + CLOB (books), public, no auth
  data/kalshi.py        public v2 API, cents→dollars, taker-fee model
  strategies/           the four scanners above
  engine/store.py       SQLite schema + logging
  engine/risk.py        RiskManager — sizing clamps, halts
  engine/paper.py       fills walk real book depth; arb baskets all-or-nothing
  engine/settle.py      resolution detection, settlement, mark-to-market
  engine/live.py        real orders; inert without the two-switch interlock
  runner.py             the loop
```
