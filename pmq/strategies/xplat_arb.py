"""Cross-platform arbitrage: the same real-world event priced on both
Kalshi and Polymarket.

If Polymarket YES ask + Kalshi NO ask < $1 (or vice versa), buying both legs
locks in the spread — provided the two markets genuinely resolve on the same
question. Matching is the dangerous part: resolution criteria can differ in
subtle ways (dates, sources, thresholds). We fuzzy-match titles + close
times, persist candidate pairs to pairs.json, and only trade pairs that are
confirmed. In paper mode pairs above the similarity threshold can be
auto-confirmed; in live mode a human must set "confirmed": true after
reading both markets' resolution rules. Kalshi taker fees are included in
the edge computation.
"""
import json
import re
import uuid
from datetime import datetime, timezone
from difflib import SequenceMatcher

from ..config import ROOT
from ..data import kalshi as ks
from ..engine import store
from ..models import Signal

PAIRS_PATH = ROOT / "pairs.json"

# Auto-confirm never fires further apart than this, regardless of how well the
# question text matches. Overridable via strategies.xplat_arb in config.json.
DEFAULT_MAX_AUTO_CONFIRM_CLOSE_DAYS = 3

_warned_auto_suppressed = False

_STOP = {"will", "the", "a", "an", "in", "on", "at", "by", "of", "to", "be", "before", "2025", "2026"}


def _norm(title: str) -> str:
    words = re.findall(r"[a-z0-9]+", title.lower())
    return " ".join(w for w in words if w not in _STOP)


def _prep(text: str) -> tuple[str, frozenset]:
    n = _norm(text)
    return n, frozenset(n.split())


def _similarity_prepped(a: tuple[str, frozenset], b: tuple[str, frozenset]) -> float:
    """Two-stage: cheap token Jaccard gates the expensive SequenceMatcher.
    Callers precompute _prep() per string — the N×M loop over both venues
    would otherwise re-normalize the same titles millions of times."""
    na, sa = a
    nb, sb = b
    jac = len(sa & sb) / len(sa | sb) if sa | sb else 0.0
    if jac < 0.4:
        return jac
    seq = SequenceMatcher(None, na, nb).ratio()
    return 0.5 * seq + 0.5 * jac


def _similarity(a: str, b: str) -> float:
    return _similarity_prepped(_prep(a), _prep(b))


def _parse_dt(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def load_pairs() -> list[dict]:
    if PAIRS_PATH.exists():
        return json.loads(PAIRS_PATH.read_text(encoding="utf-8"))
    return []


def save_pairs(pairs: list[dict]) -> None:
    PAIRS_PATH.write_text(json.dumps(pairs, indent=2), encoding="utf-8")


def discover_pairs(cfg: dict, pm_events: list[dict], kalshi_markets: list[dict]) -> list[dict]:
    """Match Polymarket binary markets to Kalshi markets; merge into pairs.json."""
    p = cfg["strategies"]["xplat_arb"]
    min_sim = p["min_match_similarity"]
    max_close_days = p.get("max_auto_confirm_close_days", DEFAULT_MAX_AUTO_CONFIRM_CLOSE_DAYS)
    auto_ok = cfg["mode"] == "paper" and p.get("auto_confirm_pairs_in_paper", False)

    # Below min_sim down to this floor: recorded unconfirmed for human review,
    # never traded until someone verifies both markets' resolution rules match.
    candidate_floor = 0.75

    pairs = load_pairs()
    known = {(x["pm_condition_id"], x["kalshi_ticker"]) for x in pairs}

    pm_bins = []
    for ev in pm_events:
        for m in ev.get("markets", []):
            from ..data import polymarket as pm

            if pm.is_tradeable(m) and len(pm.market_tokens(m)) == 2:
                pm_bins.append(m)

    # Score against both the bare market title and the event-prefixed text:
    # identical questions score ~0.95 on the bare title, while strike-style
    # markets ("Bitcoin price today?" + "$62,000 or above") need the full text.
    singles = [
        (km, _prep(km.get("title", "")), _prep(ks.match_text(km)))
        for km in kalshi_markets
        if not ks.is_parlay(km)
    ]
    for m in pm_bins:
        m_end = _parse_dt(m.get("endDate"))
        q_prep = _prep(m.get("question", ""))
        best = None
        for km, km_title, km_full in singles:
            sim = max(
                _similarity_prepped(q_prep, km_title),
                _similarity_prepped(q_prep, km_full),
            )
            if sim < candidate_floor:
                continue
            k_end = _parse_dt(km.get("close_time"))
            close_days = abs((m_end - k_end).days) if (m_end and k_end) else None
            # Venues legitimately close the same event months apart (recorded
            # pairs are review-only), but close-time skew is also how
            # different-period traps ("in 2026" vs "by 2027") sneak in, so
            # auto-confirm demands tight proximity as well as high similarity.
            if best is None or sim > best[0]:
                best = (sim, km, close_days)
        if best and (m["conditionId"], best[1]["ticker"]) not in known:
            sim, km, close_days = best
            # Auto-confirm demands high similarity AND tight close proximity.
            # Identical question text is not sufficient on its own: Kalshi
            # encodes the expiry in the ticker, not the title, so "Will X be
            # the next Prime Minister of Israel?" scores 1.000 against a
            # Polymarket question while resolving 18 years later
            # (KXNEXTISRAELPM-45JAN01). Text similarity cannot see that; the
            # close-date gap can. An unknown close date never auto-confirms.
            confirm = bool(
                auto_ok
                and sim >= min_sim
                and close_days is not None
                and close_days <= max_close_days
            )
            pairs.append(
                {
                    "pm_condition_id": m["conditionId"],
                    "pm_question": m.get("question"),
                    "kalshi_ticker": km["ticker"],
                    "kalshi_title": km.get("title"),
                    "similarity": round(sim, 3),
                    "close_days_apart": close_days,
                    "confirmed": bool(confirm),
                    "auto_confirmed": bool(confirm),
                    # Provenance. Live trades only pairs whose confirmation
                    # came from a human, so this must record who vouched.
                    "confirmed_by": "auto" if confirm else None,
                    "discovered": datetime.now(timezone.utc).isoformat(),
                }
            )
            known.add((m["conditionId"], best[1]["ticker"]))
    save_pairs(pairs)
    return pairs


def tradeable(pair: dict, live: bool) -> bool:
    """Whether a recorded pair may be traded in this mode.

    pairs.json outlives any single run and is shared across modes, so a paper
    session's self-confirmations are still sitting there marked
    `confirmed: true` when someone flips mode to live. Refusing
    machine-confirmed pairs here — not just declining to create new ones — is
    what actually enforces "a human read both resolution rules before real
    money touched this".
    """
    if not pair.get("confirmed"):
        return False
    if live and (pair.get("auto_confirmed") or pair.get("confirmed_by") == "auto"):
        return False
    return True


def reaudit_pairs(cfg: dict) -> dict:
    """Re-apply the current auto-confirm rule to already-recorded pairs.

    Confirmations are sticky: entries blessed under an older, looser rule keep
    trading until something revokes them. Only machine confirmations are
    touched — a human's `confirmed_by` is never overridden.
    """
    p = cfg["strategies"]["xplat_arb"]
    min_sim = p["min_match_similarity"]
    max_close_days = p.get("max_auto_confirm_close_days", DEFAULT_MAX_AUTO_CONFIRM_CLOSE_DAYS)

    pairs = load_pairs()
    revoked = []
    for pair in pairs:
        if not pair.get("confirmed"):
            continue
        if not (pair.get("auto_confirmed") or pair.get("confirmed_by") == "auto"):
            continue  # human-confirmed; leave alone
        sim = pair.get("similarity") or 0.0
        close_days = pair.get("close_days_apart")
        if sim >= min_sim and close_days is not None and close_days <= max_close_days:
            pair.setdefault("confirmed_by", "auto")
            continue
        if close_days is None:
            why = "close date unknown"
        elif close_days > max_close_days:
            why = f"close dates {close_days}d apart (max {max_close_days}d)"
        else:
            why = f"similarity {sim} below {min_sim}"
        pair["confirmed"] = False
        pair["auto_confirmed"] = False
        pair["confirmed_by"] = None
        pair["revoked_reason"] = why
        revoked.append(pair)
    save_pairs(pairs)
    return {
        "total": len(pairs),
        "revoked": revoked,
        "still_confirmed": sum(1 for x in pairs if x.get("confirmed")),
    }


def scan(cfg: dict, pm_events: list[dict], books_cache: dict, conn=None) -> list[Signal]:
    from ..data import polymarket as pm

    p = cfg["strategies"]["xplat_arb"]
    min_edge = p["min_edge"]
    live = cfg["mode"] == "live"
    signals: list[Signal] = []
    suppressed = 0

    pm_by_cond = {}
    for ev in pm_events:
        for m in ev.get("markets", []):
            pm_by_cond[m.get("conditionId")] = m

    for pair in load_pairs():
        if not tradeable(pair, live):
            if live and pair.get("confirmed"):
                suppressed += 1
            continue
        m = pm_by_cond.get(pair["pm_condition_id"])
        if m is None or not pm.is_tradeable(m):
            continue
        tokens = dict(pm.market_tokens(m))  # {'Yes': tid, 'No': tid}
        yes_tid, no_tid = tokens.get("Yes"), tokens.get("No")
        if not yes_tid or not no_tid:
            continue
        pm_yes, pm_no = books_cache.get(yes_tid), books_cache.get(no_tid)
        try:
            k_books = ks.fetch_orderbook(pair["kalshi_ticker"])
        except RuntimeError:
            continue
        k_yes, k_no = k_books["yes"], k_books["no"]

        # Leg combos that pay $1 exactly once: PM YES + K NO, PM NO + K YES.
        combos = [
            ("pm_yes+k_no", pm_yes, yes_tid, "Yes", k_no, "no"),
            ("pm_no+k_yes", pm_no, no_tid, "No", k_yes, "yes"),
        ]
        for name, pmb, pm_tid, pm_out, kb, k_side in combos:
            if pmb is None or pmb.best_ask is None or kb.best_ask is None:
                continue
            k_fee = ks.taker_fee(kb.best_ask, 1)  # per contract
            pm_fee = pm.taker_fee_per_share(m, pmb.best_ask)
            total = pmb.best_ask + kb.best_ask + k_fee + pm_fee
            edge = 1.0 - total
            if edge < min_edge:
                continue
            group = f"xplat-{uuid.uuid4().hex[:8]}"
            depth = min(pmb.asks[0].size, kb.asks[0].size)
            signals.append(
                Signal(
                    strategy="xplat_arb", venue="polymarket",
                    market_id=m["conditionId"], token_id=pm_tid,
                    market_name=f"{m.get('question', '?')} [{pm_out}]",
                    side="buy", limit_price=pmb.best_ask,
                    size_usd=depth * pmb.best_ask, edge=edge, group_id=group,
                    note=f"{name} sums {total:.3f} incl. both fees",
                    fee_rate_bps=int(m.get("takerBaseFee") or 0),
                )
            )
            signals.append(
                Signal(
                    strategy="xplat_arb", venue="kalshi",
                    market_id=pair["kalshi_ticker"], token_id=k_side,
                    market_name=f"{pair['kalshi_title']} [{k_side.upper()}]",
                    side="buy", limit_price=kb.best_ask,
                    size_usd=depth * kb.best_ask, edge=edge, group_id=group,
                    note=f"{name} sums {total:.3f} incl. Kalshi fee",
                )
            )

    global _warned_auto_suppressed
    if suppressed and not _warned_auto_suppressed:
        _warned_auto_suppressed = True
        msg = (
            f"xplat_arb: {suppressed} machine-confirmed pairs are NOT tradeable in live mode. "
            "Review each against both venues' resolution rules, then set "
            '"confirmed": true and "confirmed_by": "<your name>" to enable it.'
        )
        if conn is not None:
            store.log(conn, msg, level="WARN")
        else:
            print(msg, flush=True)
    return signals
