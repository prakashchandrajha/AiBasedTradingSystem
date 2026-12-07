"""
ledger.py -- integer-exact partial-fill ledger for SQLite (paper or live).

Model:   orders (intent)  ->  fill (immutable, append-only, idempotent)  ->  trade (round-trip header)
Truth:   `fill` rows.  `trade` / `orders` aggregates are caches that audit() can prove or rebuild.
Money:   INTEGER micro-rupees (u) everywhere.  1 INR = 1_000_000 u.  No floats touch money.
Rates:   INTEGER parts-per-billion (ppb).  0.025% = 250_000 ppb.
Fees:    pure function of (schedule, side, CUMULATIVE order notional).  Per-fill fee =
         F(cum_after) - F(cum_before)  => telescopes: sum of slices == fee on the whole order,
         exactly, including capped / rounded components (e.g. "Rs20 or 0.03% per executed order").

Requires SQLite >= 3.37 (STRICT tables, so a float can never sneak into an INTEGER column).
"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from decimal import Decimal, ROUND_HALF_UP
from typing import Optional

U = 1_000_000          # u per INR
PPB = 1_000_000_000
PAISE_U = 10_000       # 1 paisa in u


def to_u(inr) -> int:
    """INR (str/int/Decimal; avoid float input) -> integer micro-rupees, half-up."""
    return int((Decimal(str(inr)) * U).to_integral_value(ROUND_HALF_UP))


def u_to_inr(u: int) -> Decimal:
    return Decimal(u) / U


def _mul_round(base_u: int, rate_ppb: int, unit_u: int) -> int:
    """round_to_multiple_of(unit_u)( base_u * rate_ppb / 1e9 ), half-up, integer-only."""
    d = PPB * unit_u
    return ((base_u * rate_ppb + d // 2) // d) * unit_u


def _div_round(a: int, b: int) -> int:
    return (2 * a + b) // (2 * b)  # half-up for non-negative a, positive b


SCHEMA = """
PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL; PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS instrument(
  instrument_id INTEGER PRIMARY KEY, ticker TEXT NOT NULL UNIQUE) STRICT;

CREATE TABLE IF NOT EXISTS fee_schedule(          -- versioned: rates change, history must not
  schedule_id    INTEGER PRIMARY KEY,
  segment        TEXT NOT NULL,                   -- 'NFO_OPT_INTRADAY'
  effective_from TEXT NOT NULL,                   -- ISO date
  brokerage_ppb  INTEGER NOT NULL,                -- % of ORDER turnover
  brokerage_cap_u INTEGER NOT NULL,               -- cap per executed order
  stt_sell_ppb   INTEGER NOT NULL,
  exch_ppb       INTEGER NOT NULL,
  sebi_ppb       INTEGER NOT NULL,
  stamp_buy_ppb  INTEGER NOT NULL,
  gst_ppb        INTEGER NOT NULL,                -- on brokerage+exch+sebi
  round_u        INTEGER NOT NULL DEFAULT 10000,  -- 10000 = paisa (contract-note style), 1 = exact
  UNIQUE(segment, effective_from)) STRICT;

CREATE TABLE IF NOT EXISTS trade(
  trade_id INTEGER PRIMARY KEY,
  instrument_id INTEGER NOT NULL REFERENCES instrument,
  direction INTEGER NOT NULL CHECK(direction IN (1,-1)),      -- +1 long, -1 short
  status TEXT NOT NULL DEFAULT 'OPEN' CHECK(status IN ('OPEN','CLOSED')),
  entry_qty INTEGER NOT NULL DEFAULT 0,       entry_notional_u INTEGER NOT NULL DEFAULT 0,  -- sufficient
  exit_qty  INTEGER NOT NULL DEFAULT 0,       exit_notional_u  INTEGER NOT NULL DEFAULT 0,  -- statistics
  entry_fees_u INTEGER NOT NULL DEFAULT 0,    exit_fees_u INTEGER NOT NULL DEFAULT 0,
  realized_gross_u INTEGER NOT NULL DEFAULT 0,
  opened_ns INTEGER, closed_ns INTEGER,
  source TEXT NOT NULL DEFAULT 'LIVE',        -- 'LEGACY' rows are estimates, not executions
  
  -- Execution Metadata for wicket_keeper.py ------------------------------------
  trade_tag TEXT UNIQUE,
  sl_trigger_u INTEGER,
  atr_u INTEGER,
  anchor_price_u INTEGER,
  stranded INTEGER DEFAULT 0,
  modify_count INTEGER DEFAULT 0,
  
  CHECK(exit_qty <= entry_qty)) STRICT;

CREATE TABLE IF NOT EXISTS orders(
  order_id INTEGER PRIMARY KEY,
  trade_id INTEGER NOT NULL REFERENCES trade,
  leg TEXT NOT NULL CHECK(leg IN ('ENTRY','EXIT')),
  side TEXT NOT NULL CHECK(side IN ('B','S')),
  schedule_id INTEGER NOT NULL REFERENCES fee_schedule,
  intended_qty INTEGER NOT NULL CHECK(intended_qty>0),
  limit_price_u INTEGER,
  cum_qty INTEGER NOT NULL DEFAULT 0, cum_notional_u INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'WORKING' CHECK(status IN ('WORKING','PARTIAL','FILLED','CANCELLED')),
  created_ns INTEGER NOT NULL,
  CHECK(cum_qty <= intended_qty)) STRICT;

CREATE TABLE IF NOT EXISTS fill(                  -- append-only; never UPDATE, never DELETE
  fill_id INTEGER PRIMARY KEY,
  order_id INTEGER NOT NULL REFERENCES orders,
  exec_id TEXT NOT NULL UNIQUE,                   -- exchange/broker trade id => idempotent replays
  ts_ns INTEGER NOT NULL,
  side TEXT NOT NULL CHECK(side IN ('B','S')),
  qty INTEGER NOT NULL CHECK(qty>0),
  price_u INTEGER NOT NULL CHECK(price_u>0),
  brokerage_u INTEGER NOT NULL, stt_u INTEGER NOT NULL, exch_u INTEGER NOT NULL,
  sebi_u INTEGER NOT NULL, stamp_u INTEGER NOT NULL, gst_u INTEGER NOT NULL,
  notional_u INTEGER GENERATED ALWAYS AS (qty*price_u) VIRTUAL,
  fees_u INTEGER GENERATED ALWAYS AS (brokerage_u+stt_u+exch_u+sebi_u+stamp_u+gst_u) VIRTUAL
) STRICT;
CREATE INDEX IF NOT EXISTS fill_order ON fill(order_id);

CREATE VIEW IF NOT EXISTS v_trade AS             -- display layer; VWAPs derived, never stored
SELECT t.trade_id, i.ticker, t.direction, t.status,
  t.entry_qty, t.exit_qty, t.entry_qty - t.exit_qty AS open_qty,
  ROUND(1.0*t.entry_notional_u/t.entry_qty/1e6, 4)                         AS entry_vwap,
  CASE WHEN t.exit_qty>0 THEN ROUND(1.0*t.exit_notional_u/t.exit_qty/1e6, 4) END AS exit_vwap,
  t.realized_gross_u/1e6 AS gross_inr,
  (t.entry_fees_u + t.exit_fees_u)/1e6 AS fees_inr,
  (t.realized_gross_u - t.entry_fees_u - t.exit_fees_u)/1e6 AS net_inr, t.source
FROM trade t JOIN instrument i USING(instrument_id) WHERE t.entry_qty>0;
"""


class LedgerError(Exception):
    pass


class Ledger:
    def __init__(self, path: str = ":memory:"):
        self.db = sqlite3.connect(path, isolation_level=None, check_same_thread=False, timeout=15.0)  # manual BEGIN/COMMIT
        self.db.executescript(SCHEMA)
        self._sched: dict[int, sqlite3.Row] = {}
        self.db.row_factory = sqlite3.Row

    # ---- infra ------------------------------------------------------------- #
    @contextmanager
    def _tx(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def instrument(self, ticker: str) -> int:
        self.db.execute("INSERT OR IGNORE INTO instrument(ticker) VALUES(?)", (ticker,))
        return self.db.execute("SELECT instrument_id FROM instrument WHERE ticker=?", (ticker,)).fetchone()[0]

    def add_schedule(self, *, segment, effective_from, brokerage_pct, brokerage_cap_inr, stt_sell_pct,
                     exch_pct, sebi_pct, stamp_buy_pct, gst_pct, round_u=PAISE_U) -> int:
        """Percent inputs as strings, e.g. '0.025'. Verify against YOUR contract note."""
        ppb = lambda pct: int((Decimal(pct) * Decimal(10_000_000)).to_integral_value(ROUND_HALF_UP))
        cur = self.db.execute(
            "INSERT INTO fee_schedule(segment,effective_from,brokerage_ppb,brokerage_cap_u,stt_sell_ppb,"
            "exch_ppb,sebi_ppb,stamp_buy_ppb,gst_ppb,round_u) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (segment, effective_from, ppb(brokerage_pct), to_u(brokerage_cap_inr), ppb(stt_sell_pct),
             ppb(exch_pct), ppb(sebi_pct), ppb(stamp_buy_pct), ppb(gst_pct), round_u))
        return cur.lastrowid

    def _schedule(self, sid: int):
        if sid not in self._sched:
            self._sched[sid] = self.db.execute("SELECT * FROM fee_schedule WHERE schedule_id=?", (sid,)).fetchone()
        return self._sched[sid]

    # ---- the fee function: pure, deterministic, order-level -------------------- #
    @staticmethod
    def order_fees(s, side: str, cum_notional_u: int) -> dict:
        """Fees on an order whose CUMULATIVE executed notional is cum_notional_u."""
        r = s["round_u"]
        brok = min(s["brokerage_cap_u"], _mul_round(cum_notional_u, s["brokerage_ppb"], r))
        exch = _mul_round(cum_notional_u, s["exch_ppb"], r)
        sebi = _mul_round(cum_notional_u, s["sebi_ppb"], r)
        return {
            "brokerage_u": brok, "exch_u": exch, "sebi_u": sebi,
            "stt_u": _mul_round(cum_notional_u, s["stt_sell_ppb"], r) if side == "S" else 0,
            "stamp_u": _mul_round(cum_notional_u, s["stamp_buy_ppb"], r) if side == "B" else 0,
            "gst_u": _mul_round(brok + exch + sebi, s["gst_ppb"], r),
        }

    # ---- write path --------------------------------------------------------- #
    def open_trade(self, ticker: str, direction: int, ts_ns: int, source: str = "LIVE") -> int:
        iid = self.instrument(ticker)
        cur = self.db.execute("INSERT INTO trade(instrument_id,direction,opened_ns,source) VALUES(?,?,?,?)",
                              (iid, direction, ts_ns, source))
        return cur.lastrowid

    def new_order(self, trade_id: int, leg: str, qty: int, schedule_id: int, ts_ns: int,
                  limit_price: Optional[str] = None) -> int:
        d = self.db.execute("SELECT direction FROM trade WHERE trade_id=?", (trade_id,)).fetchone()
        if d is None:
            raise LedgerError("unknown trade")
        side = ("B" if d[0] == 1 else "S") if leg == "ENTRY" else ("S" if d[0] == 1 else "B")
        cur = self.db.execute(
            "INSERT INTO orders(trade_id,leg,side,schedule_id,intended_qty,limit_price_u,created_ns) "
            "VALUES(?,?,?,?,?,?,?)",
            (trade_id, leg, side, schedule_id, qty, to_u(limit_price) if limit_price else None, ts_ns))
        return cur.lastrowid

    def record_fill(self, order_id: int, exec_id: str, ts_ns: int, qty: int, price) -> Optional[int]:
        """One transaction: fill row + order cache + trade header. Idempotent on exec_id.
        Returns fill_id, or None if exec_id was already booked (safe to replay after a crash)."""
        price_u = to_u(price)
        with self._tx():
            if self.db.execute("SELECT 1 FROM fill WHERE exec_id=?", (exec_id,)).fetchone():
                return None
            o = self.db.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()
            if o is None or o["status"] in ("CANCELLED", "FILLED"):
                raise LedgerError(f"order {order_id} not fillable")
            if o["cum_qty"] + qty > o["intended_qty"]:
                raise LedgerError("overfill")
            t = self.db.execute("SELECT * FROM trade WHERE trade_id=?", (o["trade_id"],)).fetchone()
            if o["leg"] == "ENTRY" and t["exit_qty"] > 0:
                raise LedgerError("entry fill after exit began: open a new trade / route to exception handler")
            if o["leg"] == "EXIT" and t["exit_qty"] + qty > t["entry_qty"]:
                raise LedgerError("exit exceeds open quantity")

            notional = qty * price_u
            s = self._schedule(o["schedule_id"])
            after = self.order_fees(s, o["side"], o["cum_notional_u"] + notional)
            before = self.order_fees(s, o["side"], o["cum_notional_u"])
            fee = {k: after[k] - before[k] for k in after}          # telescoping marginal fee

            fill_id = self.db.execute(
                "INSERT INTO fill(order_id,exec_id,ts_ns,side,qty,price_u,brokerage_u,stt_u,exch_u,sebi_u,"
                "stamp_u,gst_u) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (order_id, exec_id, ts_ns, o["side"], qty, price_u, fee["brokerage_u"], fee["stt_u"],
                 fee["exch_u"], fee["sebi_u"], fee["stamp_u"], fee["gst_u"])).lastrowid
            fees_u = sum(fee.values())

            cum_q = o["cum_qty"] + qty
            self.db.execute("UPDATE orders SET cum_qty=?, cum_notional_u=cum_notional_u+?, status=? WHERE order_id=?",
                            (cum_q, notional, "FILLED" if cum_q == o["intended_qty"] else "PARTIAL", order_id))

            e_q, e_n, x_q, x_n = t["entry_qty"], t["entry_notional_u"], t["exit_qty"], t["exit_notional_u"]
            e_f, x_f = t["entry_fees_u"], t["exit_fees_u"]
            if o["leg"] == "ENTRY":
                e_q, e_n, e_f = e_q + qty, e_n + notional, e_f + fees_u
            else:
                x_q, x_n, x_f = x_q + qty, x_n + notional, x_f + fees_u
            # realized gross on the exited slice at entry VWAP: one rounding, exact when fully closed
            cost_exited = _div_round(x_q * e_n, e_q) if x_q else 0
            gross = t["direction"] * (x_n - cost_exited)
            closed = x_q == e_q and e_q > 0
            self.db.execute(
                "UPDATE trade SET entry_qty=?,entry_notional_u=?,exit_qty=?,exit_notional_u=?,entry_fees_u=?,"
                "exit_fees_u=?,realized_gross_u=?,status=?,closed_ns=? WHERE trade_id=?",
                (e_q, e_n, x_q, x_n, e_f, x_f, gross, "CLOSED" if closed else "OPEN",
                 ts_ns if closed else None, t["trade_id"]))
            return fill_id

    def cancel_order(self, order_id: int) -> None:
        self.db.execute("UPDATE orders SET status='CANCELLED' WHERE order_id=? AND status IN ('WORKING','PARTIAL')",
                        (order_id,))

    # ---- read path ---------------------------------------------------------- #
    def mtm_gross_u(self, trade_id: int, mark_price) -> int:
        """Unrealised gross on the still-open quantity, at entry VWAP cost basis."""
        t = self.db.execute("SELECT * FROM trade WHERE trade_id=?", (trade_id,)).fetchone()
        open_q = t["entry_qty"] - t["exit_qty"]
        if open_q == 0:
            return 0
        open_cost = t["entry_notional_u"] - _div_round(t["exit_qty"] * t["entry_notional_u"], t["entry_qty"])
        return t["direction"] * (open_q * to_u(mark_price) - open_cost)

    def audit(self) -> list:
        """Rebuild every header from `fill` and diff against the cached columns. Must return []."""
        q = """
        WITH agg AS (
          SELECT o.trade_id,
            SUM(CASE WHEN o.leg='ENTRY' THEN f.qty END) AS eq,  SUM(CASE WHEN o.leg='ENTRY' THEN f.notional_u END) AS en,
            SUM(CASE WHEN o.leg='EXIT'  THEN f.qty END) AS xq,  SUM(CASE WHEN o.leg='EXIT'  THEN f.notional_u END) AS xn,
            SUM(CASE WHEN o.leg='ENTRY' THEN f.fees_u END) AS ef, SUM(CASE WHEN o.leg='EXIT' THEN f.fees_u END) AS xf
          FROM fill f JOIN orders o USING(order_id) GROUP BY o.trade_id)
        SELECT t.trade_id FROM trade t LEFT JOIN agg a USING(trade_id)
        WHERE t.entry_qty<>COALESCE(a.eq,0) OR t.entry_notional_u<>COALESCE(a.en,0)
           OR t.exit_qty<>COALESCE(a.xq,0)  OR t.exit_notional_u<>COALESCE(a.xn,0)
           OR t.entry_fees_u<>COALESCE(a.ef,0) OR t.exit_fees_u<>COALESCE(a.xf,0)
        UNION ALL
        SELECT o.order_id FROM orders o
        WHERE o.cum_qty<>COALESCE((SELECT SUM(qty) FROM fill WHERE order_id=o.order_id),0)
           OR o.cum_notional_u<>COALESCE((SELECT SUM(notional_u) FROM fill WHERE order_id=o.order_id),0)"""
        return [r[0] for r in self.db.execute(q)]

    # ---- legacy migration ----------------------------------------------------- #
    def migrate_legacy(self, legacy: sqlite3.Connection, schedule_id: int) -> int:
        """paper_trades(trade_id,ticker,direction,entry_price,quantity,exit_price,pnl_rupees) -> ledger.
        Slice detail is unrecoverable: each row becomes ONE synthetic fill per leg, source='LEGACY'.
        Fees are recomputed from `schedule_id`, so net P&L will differ from the old pnl_rupees."""
        n = 0
        for tid, tk, dr, ep, q, xp, _pnl in legacy.execute(
                "SELECT trade_id,ticker,direction,entry_price,quantity,exit_price,pnl_rupees FROM paper_trades"):
            d = 1 if str(dr).upper() in ("BUY", "LONG", "1") else -1
            T = self.open_trade(tk, d, 0, source="LEGACY")
            self.record_fill(self.new_order(T, "ENTRY", q, schedule_id, 0), f"LEGACY-{tid}-E", 0, q, ep)
            if xp is not None:
                self.record_fill(self.new_order(T, "EXIT", q, schedule_id, 0), f"LEGACY-{tid}-X", 0, q, xp)
            n += 1
        return n


# --------------------------------------------------------------------------- #
# Self-test:  python ledger.py
# --------------------------------------------------------------------------- #
if __name__ == "__main__":
    import os, random, tempfile
    from fractions import Fraction

    L = Ledger()
    # Rates as of Oct-2026 research (VERIFY vs your contract note; NSE exch charge differs by source/time)
    sid = L.add_schedule(segment="NFO_OPT_INTRADAY", effective_from="2026-04-01", brokerage_pct="0.03",
                         brokerage_cap_inr="20", stt_sell_pct="0.025", exch_pct="0.0030699",
                         sebi_pct="0.0001", stamp_buy_pct="0.003", gst_pct="18")

    # ---- the user's scenario: want 1000, 300 fill then 400 at a different price, then exit in 2 tranches
    T = L.open_trade("NIFTY26OCT22500CE", +1, 1)
    eo = L.new_order(T, "ENTRY", 1000, sid, 2)
    L.record_fill(eo, "E1", 3, 300, "1250.00")
    L.record_fill(eo, "E2", 4, 400, "1250.55")
    assert L.record_fill(eo, "E2", 4, 400, "1250.55") is None          # replay is a no-op
    L.cancel_order(eo)                                                  # remaining 300 never filled
    # position is 700 long; exit across two orders / tranches
    xo = L.new_order(T, "EXIT", 700, sid, 5)
    L.record_fill(xo, "X1", 6, 250, "1252.10")
    L.record_fill(xo, "X2", 7, 450, "1251.80")

    # independent exact check with Fractions / Decimals
    ev = Fraction(300 * 125000 + 400 * 125055, 700 * 100)               # entry VWAP in INR
    xv = Fraction(250 * 125210 + 450 * 125180, 700 * 100)
    gross_exact = (xv - ev) * 700
    row = L.db.execute("SELECT * FROM trade WHERE trade_id=?", (T,)).fetchone()
    assert Fraction(row["realized_gross_u"], U) == gross_exact, (row["realized_gross_u"], gross_exact)
    assert row["status"] == "CLOSED" and L.audit() == []
    # order-level telescoping: sum of slice fees == fee on whole order
    for oid in (eo, xo):
        o = L.db.execute("SELECT * FROM orders WHERE order_id=?", (oid,)).fetchone()
        whole = L.order_fees(L._schedule(sid), o["side"], o["cum_notional_u"])
        sl = L.db.execute("SELECT SUM(brokerage_u) b,SUM(stt_u) s,SUM(exch_u) e,SUM(sebi_u) q,SUM(stamp_u) p,"
                          "SUM(gst_u) g FROM fill WHERE order_id=?", (oid,)).fetchone()
        assert (sl["b"], sl["s"], sl["e"], sl["q"], sl["p"], sl["g"]) == (
            whole["brokerage_u"], whole["stt_u"], whole["exch_u"], whole["sebi_u"], whole["stamp_u"], whole["gst_u"])
    print("trade row:", dict(L.db.execute("SELECT * FROM v_trade").fetchone()))
    print("fills:")
    for r in L.db.execute("SELECT exec_id,side,qty,price_u/1e6 px,brokerage_u/1e6 brok,stt_u/1e6 stt,exch_u/1e6 exch,"
                          "stamp_u/1e6 stamp,gst_u/1e6 gst FROM fill"):
        print("  ", dict(r))

    # open-position MTM
    T2 = L.open_trade("NIFTY26OCT22500PE", -1, 10)
    o2 = L.new_order(T2, "ENTRY", 100, sid, 11)
    L.record_fill(o2, "S1", 12, 100, "1500.00")
    L.record_fill(L.new_order(T2, "EXIT", 40, sid, 13), "S2", 14, 40, "1498.00")
    print("short 100 @1500, bought back 40 @1498; MTM gross on 60 @1499 =",
          u_to_inr(L.mtm_gross_u(T2, "1499.00")), "INR  (expect 60)")
    # error guards
    for bad in (lambda: L.record_fill(eo, "Z", 9, 1, "1"), ):
        try:
            bad()
            raise SystemExit("guard failed")
        except LedgerError as err:
            assert isinstance(err, LedgerError)

    # legacy migration
    leg = sqlite3.connect(":memory:")
    leg.execute("CREATE TABLE paper_trades(trade_id,ticker,direction,entry_price,quantity,exit_price,pnl_rupees)")
    leg.execute("INSERT INTO paper_trades VALUES(1,'NIFTY26OCT22500CE','BUY',3500.0,50,3503.5,175.0)")
    print("legacy migrated:", L.migrate_legacy(leg, sid), "audit:", L.audit())

    # ---- size & speed: 20k orders x ~2.5 fills each, on disk
    path = os.path.join(tempfile.mkdtemp(), "bench.db")
    B = Ledger(path); bsid = B.add_schedule(segment="X", effective_from="2026-04-01", brokerage_pct="0.03",
        brokerage_cap_inr="20", stt_sell_pct="0.025", exch_pct="0.0030699", sebi_pct="0.0001",
        stamp_buy_pct="0.003", gst_pct="18")
    import time; t0 = time.perf_counter(); nf = 0; rnd = random.Random(1)
    for i in range(8000):
        tr = B.open_trade(f"S{i%50}", 1, i)
        for leg in ("ENTRY", "EXIT"):
            qty = 500; oid = B.new_order(tr, leg, qty, bsid, i); left = qty
            while left:
                q = min(left, rnd.choice([100, 200, 300, 500])); left -= q; nf += 1
                B.record_fill(oid, f"{i}-{leg}-{nf}", i, q, f"{100 + rnd.random():.2f}")
    dt = time.perf_counter() - t0; B.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    sz = os.path.getsize(path)
    print(f"bench: {nf} fills, db={sz/1e6:.2f} MB => {sz/nf:.0f} B/fill all-in, {nf/dt:,.0f} fills/s, audit={B.audit()[:3]}")
    print("ALL ASSERTS PASSED")
