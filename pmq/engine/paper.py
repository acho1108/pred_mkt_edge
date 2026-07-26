"""Paper execution: fills simulated by walking the real order book, so
slippage and depth limits are honest. Arb baskets (signals sharing a
group_id) are all-or-nothing — if any leg can't fill at its limit, the
whole basket is skipped, mirroring the atomicity you'd need live.
"""
from collections import defaultdict

from ..data import kalshi as ks
from ..models import OrderBook, Signal
from . import store


def _fill_from_book(book: OrderBook, size_usd: float, limit_price: float) -> tuple[float, float]:
    """Buy up to size_usd walking asks not exceeding limit_price.
    Returns (contracts, cost)."""
    remaining_usd = size_usd
    contracts = 0.0
    for lvl in book.asks:
        if lvl.price > limit_price or remaining_usd <= 0.01:
            break
        take_c = min(lvl.size, remaining_usd / lvl.price)
        contracts += take_c
        remaining_usd -= take_c * lvl.price
    return contracts, size_usd - remaining_usd


class PaperExecutor:
    def __init__(self, cfg: dict, conn, books_cache: dict):
        self.cfg = cfg
        self.conn = conn
        self.books = books_cache  # polymarket token_id -> OrderBook

    def _book_for(self, sig: Signal) -> OrderBook | None:
        if sig.venue == "polymarket":
            return self.books.get(sig.token_id)
        if sig.venue == "kalshi":
            try:
                return ks.fetch_orderbook(sig.market_id)[sig.token_id]
            except (RuntimeError, KeyError):
                return None
        return None

    def execute(self, sized: list[tuple[Signal, float]]) -> int:
        """Execute risk-sized signals. Returns number of fills recorded."""
        groups: dict[str, list[tuple[Signal, float]]] = defaultdict(list)
        singles: list[tuple[Signal, float]] = []
        for sig, usd in sized:
            (groups[sig.group_id] if sig.group_id else singles).append((sig, usd))

        fills = 0
        for group_legs in list(groups.values()):
            # Equalize contract counts across legs so the basket stays riskless,
            # then require every leg to fill.
            plans = []
            min_contracts = float("inf")
            for sig, usd in group_legs:
                book = self._book_for(sig)
                if book is None:
                    plans = []
                    break
                contracts, cost = _fill_from_book(book, usd, sig.limit_price)
                if contracts < 1:
                    plans = []
                    break
                plans.append((sig, book, contracts))
                min_contracts = min(min_contracts, contracts)
            if not plans:
                continue
            for sig, book, _ in plans:
                self._record_fill(sig, book, target_contracts=min_contracts)
                fills += 1

        for sig, usd in singles:
            book = self._book_for(sig)
            if book is None:
                continue
            contracts, cost = _fill_from_book(book, usd, sig.limit_price)
            if contracts >= 1:
                self._record_fill(sig, book, target_contracts=contracts)
                fills += 1
        return fills

    def _record_fill(self, sig: Signal, book: OrderBook, target_contracts: float) -> None:
        filled, cost = book.cost_to_buy(target_contracts)
        if filled < target_contracts - 1e-6:
            return
        avg = cost / filled
        if sig.venue == "kalshi":
            fee = ks.taker_fee(avg, filled)
        else:
            fee = sig.fee_rate_bps / 1e4 * min(avg, 1 - avg) * filled
        cash = store.get_state(self.conn, "cash", 0.0) or 0.0
        total = cost + fee
        if total > cash:
            return
        store.set_state(self.conn, "cash", cash - total)
        self.conn.execute(
            "INSERT INTO trades(ts, mode, strategy, venue, market_id, token_id, market_name,"
            " side, contracts, avg_price, cost_usd, fee_usd, group_id, note)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (store.now(), "paper", sig.strategy, sig.venue, sig.market_id, sig.token_id,
             sig.market_name, sig.side, filled, avg, cost, fee, sig.group_id, sig.note),
        )
        self.conn.execute(
            "INSERT INTO positions(venue, market_id, token_id, market_name, strategy,"
            " contracts, cost_usd, opened_ts) VALUES(?,?,?,?,?,?,?,?)"
            " ON CONFLICT(venue, market_id, token_id) DO UPDATE SET"
            " contracts = contracts + excluded.contracts,"
            " cost_usd = cost_usd + excluded.cost_usd",
            (sig.venue, sig.market_id, sig.token_id, sig.market_name, sig.strategy,
             filled, total, store.now()),
        )
        store.log(
            self.conn,
            f"FILL {sig.strategy} {sig.market_name}: {filled:.0f} @ {avg:.3f} "
            f"(${total:.2f}, edge {sig.edge:.3f})",
        )
