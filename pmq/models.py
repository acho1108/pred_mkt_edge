"""Core datatypes shared across the system."""
from dataclasses import dataclass, field


@dataclass
class BookLevel:
    price: float  # dollars, 0..1
    size: float   # contracts


@dataclass
class OrderBook:
    """Normalized order book for one outcome token. bids desc, asks asc."""
    bids: list[BookLevel] = field(default_factory=list)
    asks: list[BookLevel] = field(default_factory=list)

    @property
    def best_bid(self) -> float | None:
        return self.bids[0].price if self.bids else None

    @property
    def best_ask(self) -> float | None:
        return self.asks[0].price if self.asks else None

    def cost_to_buy(self, contracts: float) -> tuple[float, float]:
        """Walk the asks. Returns (contracts_filled, total_cost_usd)."""
        remaining = contracts
        cost = 0.0
        for lvl in self.asks:
            take = min(remaining, lvl.size)
            cost += take * lvl.price
            remaining -= take
            if remaining <= 1e-9:
                break
        return contracts - remaining, cost


@dataclass
class Signal:
    """A proposed trade emitted by a strategy."""
    strategy: str
    venue: str            # 'polymarket' | 'kalshi'
    market_id: str        # condition id / ticker
    token_id: str         # CLOB token id (polymarket) or 'yes'/'no' (kalshi)
    market_name: str
    side: str             # 'buy' (v1 only takes liquidity on the buy side)
    limit_price: float    # worst acceptable price in dollars
    size_usd: float       # target notional
    edge: float           # expected profit per $1 of payout
    group_id: str = ""    # legs sharing a group_id form one atomic arb basket
    note: str = ""
    fee_rate_bps: int = 0  # Polymarket taker base fee (gamma takerBaseFee); fee = bps/1e4 * min(p,1-p) * shares


@dataclass
class Fill:
    signal: Signal
    contracts: float
    avg_price: float
    cost_usd: float
    fee_usd: float
