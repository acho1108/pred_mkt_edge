"""Pre-trade risk checks. Every order passes through here in both modes.

Controls:
- kill switch: a file named KILL in the project root halts all trading
- daily loss limit: trading stops for the UTC day once breached
- per-position, per-strategy, and total exposure caps as % of equity
- absolute per-order notional cap
"""
from datetime import datetime, timezone

from ..config import KILL_FILE
from ..models import Signal
from . import store

MIN_ORDER_USD = 5.0  # not worth the round-trip below this


class RiskManager:
    def __init__(self, cfg: dict, conn):
        self.cfg = cfg["risk"]
        self.conn = conn

    def _equity(self) -> float:
        row = self.conn.execute("SELECT equity FROM equity ORDER BY ts DESC LIMIT 1").fetchone()
        if row:
            return row["equity"]
        return store.get_state(self.conn, "cash", 0.0) or 0.0

    def _day_start_equity(self) -> float:
        day = datetime.now(timezone.utc).date().isoformat()
        row = self.conn.execute(
            "SELECT equity FROM equity WHERE ts >= ? ORDER BY ts ASC LIMIT 1", (day,)
        ).fetchone()
        return row["equity"] if row else self._equity()

    def halted(self) -> str | None:
        """Returns a reason string if all trading should halt, else None."""
        if KILL_FILE.exists():
            return "KILL file present"
        eq, day0 = self._equity(), self._day_start_equity()
        if day0 > 0 and (day0 - eq) / day0 >= self.cfg["daily_loss_limit_pct"]:
            return f"daily loss limit hit ({day0 - eq:.2f} USD down from {day0:.2f})"
        return None

    def strategy_exposure(self, strategy: str) -> float:
        row = self.conn.execute(
            "SELECT COALESCE(SUM(cost_usd),0) c FROM positions WHERE strategy=?", (strategy,)
        ).fetchone()
        return row["c"]

    def total_exposure(self) -> float:
        row = self.conn.execute("SELECT COALESCE(SUM(cost_usd),0) c FROM positions").fetchone()
        return row["c"]

    def size_order(self, sig: Signal, min_notional: float | None = None) -> tuple[float, str]:
        """Clamp a signal's notional to risk limits. Returns (usd, reason_if_zero).

        `min_notional` overrides the standalone-order floor. Arb baskets pass
        0: a hedged leg can legitimately be worth cents — a 0.2c longshot
        against a 92c other side — and rejecting the small leg silently killed
        the entire basket. The caller checks the basket total instead.

        The reason string names the *binding* constraint. It is the only
        explanation of why a signal never became a fill, so it must be
        specific enough to act on.
        """
        floor = MIN_ORDER_USD if min_notional is None else min_notional
        eq = self._equity()
        if eq <= 0:
            return 0.0, "no equity"
        cash = store.get_state(self.conn, "cash", 0.0) or 0.0

        bounds = {
            "signal size": sig.size_usd,
            "max_order_usd": self.cfg["max_order_usd"],
            "max_position_pct": eq * self.cfg["max_position_pct"],
            "max_strategy_exposure_pct": (
                eq * self.cfg["max_strategy_exposure_pct"] - self.strategy_exposure(sig.strategy)
            ),
            "max_total_exposure_pct": (
                eq * self.cfg["max_total_exposure_pct"] - self.total_exposure()
            ),
            "available cash": cash,
        }
        name, cap = min(bounds.items(), key=lambda kv: kv[1])
        if cap <= 0:
            return 0.0, f"{name} exhausted (${cap:.2f})"
        if cap < floor:
            return 0.0, f"${cap:.2f} below ${floor:.2f} minimum order (bound by {name})"
        return cap, ""
