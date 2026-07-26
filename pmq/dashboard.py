"""Local web dashboard: live view of the trader's state out of pmq.db.

Runs as a daemon thread inside the trading loop (one process, always in
sync), or standalone via `python -m pmq dashboard`. Binds 127.0.0.1 only —
this is an operator console, not a public site.
"""
import json
import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .config import CONFIG_PATH, DB_PATH, KILL_FILE

DEFAULT_PORT = 8787


def _db() -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    return conn


def _rows(conn, sql, args=()) -> list[dict]:
    return [dict(r) for r in conn.execute(sql, args).fetchall()]


def summary() -> dict:
    with open(CONFIG_PATH, encoding="utf-8") as f:
        cfg = json.load(f)
    conn = _db()
    try:
        cash_row = conn.execute("SELECT value FROM state WHERE key='cash'").fetchone()
        eq = _rows(conn, "SELECT * FROM equity ORDER BY ts DESC LIMIT 1")
        pnl = conn.execute("SELECT COALESCE(SUM(pnl_usd),0) p, COUNT(*) n FROM settlements").fetchone()
        return {
            "mode": cfg.get("mode"),
            "killed": KILL_FILE.exists(),
            "cash": cash_row["value"] if cash_row else None,
            "equity": eq[0] if eq else None,
            "starting_cash": cfg.get("paper_starting_cash"),
            "realized_pnl": pnl["p"],
            "settled_count": pnl["n"],
            "equity_curve": _rows(
                conn,
                "SELECT ts, equity FROM equity ORDER BY ts DESC LIMIT 2000",
            )[::-1],
            "strategy_pnl": _rows(
                conn,
                "SELECT strategy, COUNT(*) n, SUM(pnl_usd) pnl, SUM(cost_usd) cost,"
                " SUM(CASE WHEN pnl_usd > 0 THEN 1 ELSE 0 END) wins"
                " FROM settlements GROUP BY strategy ORDER BY pnl DESC",
            ),
            "positions": _rows(conn, "SELECT * FROM positions ORDER BY opened_ts DESC"),
            "trades": _rows(conn, "SELECT * FROM trades ORDER BY id DESC LIMIT 50"),
            "settlements": _rows(conn, "SELECT * FROM settlements ORDER BY id DESC LIMIT 50"),
            "log": _rows(conn, "SELECT * FROM runlog ORDER BY ts DESC LIMIT 40"),
        }
    finally:
        conn.close()


PAGE = """<!doctype html>
<html><head><meta charset="utf-8"><title>pmq trader</title>
<style>
 :root { --bg:#0d1117; --card:#161b22; --line:#30363d; --txt:#e6edf3; --dim:#8b949e;
         --green:#3fb950; --red:#f85149; --accent:#58a6ff; }
 * { box-sizing:border-box; }
 body { margin:0; background:var(--bg); color:var(--txt);
        font:14px/1.45 ui-monospace,SFMono-Regular,Consolas,monospace; padding:16px; }
 h1 { font-size:18px; margin:0 0 4px; } h2 { font-size:13px; color:var(--dim);
      text-transform:uppercase; letter-spacing:.08em; margin:0 0 8px; }
 .grid { display:grid; gap:14px; grid-template-columns:repeat(auto-fit,minmax(340px,1fr)); }
 .card { background:var(--card); border:1px solid var(--line); border-radius:8px; padding:14px; }
 .wide { grid-column:1/-1; }
 .kpis { display:flex; gap:26px; flex-wrap:wrap; margin:10px 0 2px; }
 .kpi .v { font-size:22px; font-weight:600; } .kpi .l { color:var(--dim); font-size:11px;
      text-transform:uppercase; letter-spacing:.08em; }
 .pos { color:var(--green); } .neg { color:var(--red); }
 table { width:100%; border-collapse:collapse; font-size:12.5px; }
 th { text-align:left; color:var(--dim); font-weight:500; padding:3px 8px 3px 0; }
 td { padding:3px 8px 3px 0; border-top:1px solid var(--line); vertical-align:top; }
 td.r, th.r { text-align:right; }
 .badge { display:inline-block; padding:2px 10px; border-radius:12px; font-size:12px; font-weight:600; }
 .paper { background:#1f6feb33; color:var(--accent); }
 .live { background:#f8514933; color:var(--red); }
 .halt { background:var(--red); color:#fff; }
 #log { max-height:300px; overflow-y:auto; font-size:12px; color:var(--dim); }
 #log .E { color:var(--red); } #log .T { color:var(--green); }
 canvas { width:100%; height:220px; }
 .muted { color:var(--dim); }
</style></head><body>
<h1>pmq — prediction market trader <span id="mode" class="badge paper">…</span>
    <span id="halted" style="display:none" class="badge halt">HALTED (KILL file)</span></h1>
<div class="muted" id="updated">loading…</div>
<div class="kpis">
 <div class="kpi"><div class="v" id="equity">—</div><div class="l">equity</div></div>
 <div class="kpi"><div class="v" id="cash">—</div><div class="l">cash</div></div>
 <div class="kpi"><div class="v" id="unreal">—</div><div class="l">open exposure</div></div>
 <div class="kpi"><div class="v" id="realized">—</div><div class="l">realized P&amp;L</div></div>
 <div class="kpi"><div class="v" id="total">—</div><div class="l">total P&amp;L</div></div>
</div>
<div class="grid" style="margin-top:14px">
 <div class="card wide"><h2>Equity</h2><canvas id="chart" height="220"></canvas></div>
 <div class="card"><h2>Open positions (<span id="npos">0</span>)</h2>
   <table id="positions"><thead><tr><th>strategy</th><th>market</th>
   <th class="r">qty</th><th class="r">cost $</th></tr></thead><tbody></tbody></table></div>
 <div class="card"><h2>Realized edge by strategy</h2>
   <table id="stratpnl"><thead><tr><th>strategy</th><th class="r">settled</th>
   <th class="r">wins</th><th class="r">cost $</th><th class="r">P&amp;L $</th><th class="r">ROI</th></tr></thead><tbody></tbody></table></div>
 <div class="card"><h2>Settlements — realized results</h2>
   <table id="settlements"><thead><tr><th>time</th><th>market</th>
   <th class="r">cost $</th><th class="r">payout $</th><th class="r">P&amp;L $</th></tr></thead><tbody></tbody></table></div>
 <div class="card"><h2>Recent trades</h2>
   <table id="trades"><thead><tr><th>time</th><th>strategy</th><th>market</th>
   <th class="r">qty@px</th><th class="r">cost $</th></tr></thead><tbody></tbody></table></div>
 <div class="card"><h2>Log</h2><div id="log"></div></div>
</div>
<script>
const $ = id => document.getElementById(id);
const usd = x => x==null ? "—" : "$"+Number(x).toLocaleString(undefined,{minimumFractionDigits:2,maximumFractionDigits:2});
const cls = x => x>=0 ? "pos" : "neg";
const t = s => (s||"").replace("T"," ").slice(5,16);

function drawChart(pts, start){
  const c = $("chart"), ctx = c.getContext("2d");
  const W = c.width = c.clientWidth * devicePixelRatio, H = c.height = 220 * devicePixelRatio;
  ctx.clearRect(0,0,W,H);
  if (pts.length < 2) { return; }
  const vals = pts.map(p=>p.equity);
  let lo = Math.min(...vals, start), hi = Math.max(...vals, start);
  const pad = Math.max((hi-lo)*0.15, 0.5); lo-=pad; hi+=pad;
  const X = i => 8 + i*(W-16)/(pts.length-1), Y = v => H-18-(v-lo)*(H-36)/(hi-lo);
  ctx.strokeStyle = "#30363d"; ctx.setLineDash([4,4]); ctx.beginPath();
  ctx.moveTo(0,Y(start)); ctx.lineTo(W,Y(start)); ctx.stroke(); ctx.setLineDash([]);
  ctx.strokeStyle = vals[vals.length-1] >= start ? "#3fb950" : "#f85149";
  ctx.lineWidth = 2*devicePixelRatio; ctx.beginPath();
  pts.forEach((p,i)=> i ? ctx.lineTo(X(i),Y(p.equity)) : ctx.moveTo(X(0),Y(p.equity)));
  ctx.stroke();
  ctx.fillStyle = "#8b949e"; ctx.font = `${11*devicePixelRatio}px monospace`;
  ctx.fillText(usd(hi-0), 8, 12*devicePixelRatio);
  ctx.fillText(usd(lo-0), 8, H-6);
}

async function refresh(){
  try {
    const d = await (await fetch("/api/summary")).json();
    $("mode").textContent = d.mode.toUpperCase();
    $("mode").className = "badge " + d.mode;
    $("halted").style.display = d.killed ? "" : "none";
    const eq = d.equity ? d.equity.equity : d.cash;
    const expo = d.equity ? d.equity.positions_value : 0;
    const total = eq - d.starting_cash;
    $("equity").textContent = usd(eq);
    $("cash").textContent = usd(d.cash);
    $("unreal").textContent = usd(expo);
    $("realized").textContent = usd(d.realized_pnl); $("realized").className = "v "+cls(d.realized_pnl);
    $("total").textContent = (total>=0?"+":"")+usd(total).slice(total<0?0:0); $("total").className = "v "+cls(total);
    $("updated").textContent = "last cycle " + (d.equity ? d.equity.ts.replace("T"," ") : "n/a") +
      " · " + d.settled_count + " settled · auto-refresh 15s";
    drawChart(d.equity_curve, d.starting_cash);
    $("npos").textContent = d.positions.length;
    $("positions").tBodies[0].innerHTML = d.positions.map(p=>
      `<tr><td>${p.strategy}</td><td>${p.market_name}</td><td class="r">${Math.round(p.contracts)}</td><td class="r">${(+p.cost_usd).toFixed(2)}</td></tr>`).join("");
    $("stratpnl").tBodies[0].innerHTML = d.strategy_pnl.map(s=>
      `<tr><td>${s.strategy}</td><td class="r">${s.n}</td><td class="r">${s.wins}</td><td class="r">${(+s.cost).toFixed(2)}</td><td class="r ${cls(s.pnl)}">${(+s.pnl).toFixed(2)}</td><td class="r ${cls(s.pnl)}">${(100*s.pnl/s.cost).toFixed(1)}%</td></tr>`).join("")
      || "<tr><td colspan=6 class='muted'>no settled positions yet</td></tr>";
    $("settlements").tBodies[0].innerHTML = d.settlements.map(s=>
      `<tr><td>${t(s.ts)}</td><td>${s.market_name}</td><td class="r">${(+s.cost_usd).toFixed(2)}</td><td class="r">${(+s.payout_usd).toFixed(2)}</td><td class="r ${cls(s.pnl_usd)}">${(+s.pnl_usd).toFixed(2)}</td></tr>`).join("")
      || "<tr><td colspan=5 class='muted'>none yet — first positions resolve within hours</td></tr>";
    $("trades").tBodies[0].innerHTML = d.trades.map(x=>
      `<tr><td>${t(x.ts)}</td><td>${x.strategy}</td><td>${x.market_name}</td><td class="r">${Math.round(x.contracts)}@${(+x.avg_price).toFixed(3)}</td><td class="r">${(+x.cost_usd).toFixed(2)}</td></tr>`).join("");
    $("log").innerHTML = d.log.map(l=>
      `<div class="${l.level[0]}">${t(l.ts)} ${l.level} ${l.msg.replace(/</g,"&lt;")}</div>`).join("");
  } catch(e) { $("updated").textContent = "refresh failed: " + e; }
}
refresh(); setInterval(refresh, 15000);
</script></body></html>"""


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802 (stdlib API)
        try:
            if self.path.startswith("/api/summary"):
                body = json.dumps(summary()).encode()
                ctype = "application/json"
            elif self.path == "/" or self.path.startswith("/index"):
                body = PAGE.encode()
                ctype = "text/html; charset=utf-8"
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
        except (sqlite3.Error, OSError) as e:
            self.send_error(500, str(e))

    def log_message(self, *args):  # silence per-request stderr noise
        pass


def serve(port: int = DEFAULT_PORT, background: bool = False) -> ThreadingHTTPServer | None:
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    if background:
        threading.Thread(target=server.serve_forever, daemon=True, name="dashboard").start()
        return server
    print(f"dashboard: http://127.0.0.1:{port}", flush=True)
    server.serve_forever()
    return None
