"""Live execution — real money. Inert unless BOTH conditions hold:

1. config.json has "mode": "live"
2. the env var named by live.require_ack_env equals "yes"

plus per-venue credentials in the environment. Keys are never written to
disk by this program. Start live with tiny risk caps and watch the first
sessions; paper fills are optimistic versus live (no queue position, no
partial-leg risk on arb baskets).

Kalshi:     API key id + RSA private key file (kalshi.com -> account -> API).
Polymarket: Polygon wallet private key with USDC, via py-clob-client
            (python -m pip install py-clob-client).
"""
import base64
import os
import time

import requests

from ..config import live_trading_armed
from ..models import Signal

KALSHI_BASE = "https://api.elections.kalshi.com"


class LiveExecutor:
    def __init__(self, cfg: dict, conn):
        if not live_trading_armed(cfg):
            raise RuntimeError(
                "Live trading is not armed. Set mode='live' in config.json AND "
                f"set {cfg['live']['require_ack_env']}=yes in the environment."
            )
        self.cfg = cfg
        self.conn = conn
        self._kalshi_key_id = os.environ.get(cfg["live"]["kalshi_api_key_id_env"])
        self._kalshi_pk_path = os.environ.get(cfg["live"]["kalshi_private_key_path_env"])
        self._pm_client = None

    # ---------------- Kalshi ----------------
    def _kalshi_headers(self, method: str, path: str) -> dict:
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import padding

        with open(self._kalshi_pk_path, "rb") as f:
            key = serialization.load_pem_private_key(f.read(), password=None)
        ts = str(int(time.time() * 1000))
        msg = (ts + method + path).encode()
        sig = key.sign(
            msg,
            padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH),
            hashes.SHA256(),
        )
        return {
            "KALSHI-ACCESS-KEY": self._kalshi_key_id,
            "KALSHI-ACCESS-SIGNATURE": base64.b64encode(sig).decode(),
            "KALSHI-ACCESS-TIMESTAMP": ts,
            "Content-Type": "application/json",
        }

    def _kalshi_order(self, sig: Signal, contracts: int) -> dict:
        if not (self._kalshi_key_id and self._kalshi_pk_path):
            raise RuntimeError("Kalshi credentials not configured")
        path = "/trade-api/v2/portfolio/orders"
        body = {
            "ticker": sig.market_id,
            "action": "buy",
            "side": sig.token_id,  # 'yes' | 'no'
            "count": contracts,
            "type": "limit",
            f"{sig.token_id}_price": int(round(sig.limit_price * 100)),
            "time_in_force": "immediate_or_cancel",
        }
        r = requests.post(KALSHI_BASE + path, json=body,
                          headers=self._kalshi_headers("POST", path), timeout=20)
        r.raise_for_status()
        return r.json()

    # ---------------- Polymarket ----------------
    def _polymarket_client(self):
        if self._pm_client is None:
            from py_clob_client.client import ClobClient  # installed separately for live use

            pk = os.environ.get(self.cfg["live"]["polymarket_private_key_env"])
            funder = os.environ.get(self.cfg["live"]["polymarket_funder_env"])
            if not pk:
                raise RuntimeError("Polymarket private key not configured")
            self._pm_client = ClobClient(
                "https://clob.polymarket.com", key=pk, chain_id=137,
                signature_type=1, funder=funder,
            )
            self._pm_client.set_api_creds(self._pm_client.create_or_derive_api_creds())
        return self._pm_client

    def _polymarket_order(self, sig: Signal, contracts: float) -> dict:
        from py_clob_client.clob_types import OrderArgs, OrderType
        from py_clob_client.order_builder.constants import BUY

        client = self._polymarket_client()
        order = client.create_order(OrderArgs(
            price=round(sig.limit_price, 3), size=round(contracts, 2),
            side=BUY, token_id=sig.token_id,
        ))
        return client.post_order(order, OrderType.FOK)

    # ---------------- entry point ----------------
    def execute(self, sized: list[tuple[Signal, float]]) -> int:
        from . import store

        fills = 0
        for sig, usd in sized:
            contracts = int(usd / max(sig.limit_price, 0.01))
            if contracts < 1:
                continue
            try:
                if sig.venue == "kalshi":
                    res = self._kalshi_order(sig, contracts)
                else:
                    res = self._polymarket_order(sig, contracts)
                store.log(self.conn, f"LIVE ORDER {sig.market_name}: {res}", level="TRADE")
                fills += 1
            except Exception as e:  # noqa: BLE001 — never let one venue error kill the loop
                store.log(self.conn, f"LIVE ORDER FAILED {sig.market_name}: {e}", level="ERROR")
        return fills
