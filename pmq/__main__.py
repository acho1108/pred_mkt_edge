"""CLI entry point.

  python -m pmq scan       one scan cycle, print signals, no trades
  python -m pmq once       one full trade cycle then exit
  python -m pmq run        continuous trading loop (serves dashboard too)
  python -m pmq status     portfolio, P&L, recent activity
  python -m pmq dashboard  dashboard only (view without trading)
  python -m pmq audit-pairs  re-apply the auto-confirm rule to pairs.json
"""
import sys

if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from . import config
from .engine import store


def cmd_scan() -> None:
    cfg = config.load()
    cfg = {**cfg, "mode": "paper"}
    conn = store.connect()
    if store.get_state(conn, "cash") is None:
        store.set_state(conn, "cash", cfg["paper_starting_cash"])
    from .data import polymarket as pm
    from .runner import _collect_token_ids
    from .strategies import favorite_decay, pm_binary_arb, pm_negrisk_arb, xplat_arb

    n = max(cfg["strategies"]["pm_binary_arb"]["scan_top_events"],
            cfg["strategies"]["pm_negrisk_arb"]["scan_top_events"])
    print(f"fetching top {n} Polymarket events...")
    events = pm.fetch_top_events(n)
    print(f"fetching order books for {len(events)} events...")
    books = pm.fetch_books(_collect_token_ids(events))

    signals = []
    signals += pm_binary_arb.scan(cfg, events, books)
    signals += pm_negrisk_arb.scan(cfg, events, books)
    signals += xplat_arb.scan(cfg, events, books)
    signals += favorite_decay.scan(cfg, events, books, set())

    if not signals:
        print("no signals this scan (normal — real arbs are scarce and close fast)")
    for s in sorted(signals, key=lambda x: -x.edge):
        print(f"  [{s.strategy}] edge={s.edge:.3f} ${s.size_usd:>8.2f}  {s.market_name}  ({s.note})")


def cmd_status() -> None:
    conn = store.connect()
    cash = store.get_state(conn, "cash", 0.0) or 0.0
    row = conn.execute("SELECT * FROM equity ORDER BY ts DESC LIMIT 1").fetchone()
    print(f"cash:   ${cash:,.2f}")
    if row:
        print(f"equity: ${row['equity']:,.2f} (positions ${row['positions_value']:,.2f}) as of {row['ts']}")
    pnl = conn.execute("SELECT COALESCE(SUM(pnl_usd),0) p, COUNT(*) n FROM settlements").fetchone()
    print(f"settled: {pnl['n']} positions, realized P&L ${pnl['p']:+,.2f}")
    print("\nopen positions:")
    for r in conn.execute("SELECT * FROM positions ORDER BY opened_ts DESC"):
        print(f"  [{r['strategy']}] {r['market_name']}: {r['contracts']:.0f} contracts, cost ${r['cost_usd']:.2f}")
    print("\nlast 15 log lines:")
    for r in conn.execute("SELECT * FROM runlog ORDER BY ts DESC LIMIT 15"):
        print(f"  {r['ts']} {r['level']} {r['msg'][:140]}")


def cmd_audit_pairs() -> None:
    from .strategies import xplat_arb

    cfg = config.load()
    res = xplat_arb.reaudit_pairs(cfg)
    revoked = res["revoked"]
    print(f"pairs re-audited:  {res['total']}")
    print(f"  revoked:         {len(revoked)}")
    print(f"  still confirmed: {res['still_confirmed']}")
    if revoked:
        print("\nrevoked (no longer tradeable until a human confirms them):")
        for p in revoked[:25]:
            print(f"  - {p['revoked_reason']:38s} {p['pm_question'][:58]}")
        if len(revoked) > 25:
            print(f"  ... and {len(revoked) - 25} more")


def main() -> None:
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    if cmd == "scan":
        cmd_scan()
    elif cmd == "once":
        from .runner import main_loop

        main_loop(once=True)
    elif cmd == "run":
        from .runner import main_loop

        main_loop(once=False)
    elif cmd == "status":
        cmd_status()
    elif cmd == "audit-pairs":
        cmd_audit_pairs()
    elif cmd == "dashboard":
        from . import dashboard

        cfg = config.load()
        dashboard.serve(cfg.get("dashboard", {}).get("port", dashboard.DEFAULT_PORT))
    elif cmd == "research":
        from . import collector

        for k, v in collector.research_status().items():
            print(f"  {k}: {v}")
    else:
        print(__doc__)
        sys.exit(1)


if __name__ == "__main__":
    main()
